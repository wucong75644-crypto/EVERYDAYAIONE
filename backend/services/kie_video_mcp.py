"""Personal, bearer-authenticated KIE video tools; no application-user billing."""

import asyncio
from contextlib import aclosing
import time
import json
import re
import secrets
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from services.kie_mcp_player import PlayerMCP, PLAYER_URI, playable_urls
from mcp.types import ToolAnnotations
from pydantic import Field
from loguru import logger
from starlette.responses import JSONResponse

from core.config import get_settings
from core.redis import RedisClient
from services.kie_mcp_playback import PlaybackObservation
from services.kie_mcp_recovery import failure_details
from services.kie_mcp_task_flow import store, task_view
from services.kie_video_models import MODELS, VideoModel, build_video_input, public_catalog
from services.kie_video_requests import VideoRequest, ReferenceVideoMetadata, request_fingerprint
from services.kie_video_pricing import estimate_request, enforce_estimated_budget
from services.kie_video_recommendations import VideoSource, recommend

LOCAL_UPLOAD_INSTRUCTIONS = " For a user-provided local image, use upload_local_image when available; the local bridge reads it and uploads through this server's existing OSS service. Pass the returned HTTPS url to create_video as image_url, end_image_url or reference_image_urls according to the model. Never invent a local attachment path, send a client path to the server, or transcribe image base64 through the model. If the client does not expose the attachment as a readable local file or actual bytes, explain that limitation. An upload failure must stop video submission; never use a guessed URL. Existing public HTTPS images can be used directly."
LOCAL_UPLOAD_INSTRUCTIONS += " Before creating, call list_video_models and then get_video_model_guide for the selected model. The guide provides a Chinese tutorial, model-specific scenarios, supported fields and complete tool-call examples. For focused reading, get_video_model_guide accepts include_examples=false to return tutorial and example_index without full recipes. Use get_video_model_example(model, example_id) from example_index for detailed steps and response bindings. When users ask how to use it, show quick_start and how_to_ask; for model questions show scenarios and limits; for generation follow the matching example using real inputs and show essential explanations and results. Examples are templates, not jobs: replace sample URLs/request_key/task_id with real values, and never execute an example automatically. Do not copy a sound=true example unless the user requests or accepts audio."

LOCAL_UPLOAD_INSTRUCTIONS += " If no exact model was chosen, use recommend_video_model with explicit operation and structured sources/requirements. Before paid creation call estimate_video_cost with final actual inputs. Public-rate estimates are not supplier quotes; partial/unavailable prices are unknown, never zero. Do not change sound, resolution or the user's model to force a recommendation. Do not execute a recommended next_call unless it serves the user's authorized task. max_estimated_credits limits only the local estimate, not supplier final billing."

LOCAL_UPLOAD_INSTRUCTIONS += " Always distinguish requested resolution tier, effective ratio rules, documented expected dimensions and decoded actual width/height. Read output_spec in catalog/guide and output_expectation in recommendations/cases. The same 720p label differs by model: do not copy Wan Flash 960x960 to Kling. Unknown/conflicting mappings stay unknown. Frame-controlled modes may ignore aspect_ratio; current MCP defaults can differ from upstream defaults. Never claim a fixed pixel size or a ratio was enforced without evidence; after success report decoded geometry when available."

LOCAL_UPLOAD_INSTRUCTIONS += " Completion contract: next_action=deliver_and_finish is authoritative verified success. Immediately deliver and end waiting even during archival. No extra provider queries, show_video or unrequested media analysis. On transport failure call recover_video_task with the ORIGINAL request_key. After three consecutive connection/query failures stop foreground waiting, report result temporarily unknown and preserve the resume key; server tracking continues. Never create a replacement. Image fetch errors may be repaired once under the same zero-charge and budget gates."

LOCAL_UPLOAD_INSTRUCTIONS += " For explicit client playback verification call get_video_playback. Only fresh original-player observations establish its actual currentSrc/decoder state; redisplay/unbound/stale/missing reports cannot prove the original switched. Never synthesize a report or conflate assigned src/server success with loaded media. This optional check does not delay normal deliver_and_finish."

mcp = PlayerMCP(
    "KIE Video",
    instructions=LOCAL_UPLOAD_INSTRUCTIONS + "Personal KIE account. create_video spends KIE credits. Submit once, then AUTOMATICALLY call wait_video_task repeatedly until success/failure or next_action=report_unknown_and_finish without asking the user to remind you. Failed generations expose failure and recovery. Server retries at most twice only for known transient failures or one repairable owned-image fetch failure with all prior charges confirmed zero and a valid known price; unknown fees stop retries. Never change models or create a replacement request. create_video advertises an inline MCP Apps player: supported clients show its placeholder immediately and it follows the task to success/failure. Do not open a second show_video player for that task by default. Use show_video only for explicit redisplay/recovery or clients that require a separate display tool; never wait for a user to ask for display. Never embed MP4 using Markdown image syntax. If the client does not render MCP Apps, provide its video URL as a normal link and state that inline playback is unavailable. A bounded wait timing out does not mean generation failed. On disconnection use recover_video_task with the original request_key, or list_video_tasks to resume by saved ID; never resubmit. If repeated wait calls report query errors, report the outage instead of claiming success. Never retry an uncertain submission with a new request_key. sound defaults to false. Kling 4.0/Flash have no upstream mute switch: require explicit sound=true to accept native audio, and never enable it automatically for a silent request. When the user requests speech, narration, dialogue, music, sound effects or ambient sound, set sound=true and describe the desired audio and exact spoken lines in prompt. Keep sound=false for silent videos or when audio is not requested; choose a model supporting audio off in that case. Enabling sound can increase KIE charges. Call list_video_models before choosing a model: each model has different durations, resolutions and image inputs. Respect user model choices; do not silently fall back or generate multiple paid candidates.",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
)

# A local stdio bridge exposes upload_local_image and supplies bytes to upload_image.
# Remote HTTP clients must supply actual attachment bytes; server paths are not inputs.


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def upload_image(
    image_data: Annotated[str, Field(description="Actual image bytes encoded as base64 or a data:image/...;base64 URL. JPEG/PNG/GIF/WebP, at most 10MB decoded. Local bridge supplies these bytes automatically; never ask the model to transcribe base64.")],
) -> dict:
    """Upload a supplied image through existing OSS storage and return its public HTTPS url. No KIE generation or KIE credits. For local attachments use the local bridge's upload_local_image tool. On failure do not call create_video or guess a URL. Model-specific image limits still apply."""
    from services.kie_mcp_upload import upload_image_data
    return await upload_image_data(image_data)


async def kie_request(method: str, path: str, **kwargs) -> dict:
    key = get_settings().kie_api_key
    if not key:
        raise ValueError("KIE_API_KEY is not configured on the server")
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.request(
                method, "https://api.kie.ai/api/v1/jobs/" + path,
                headers={"Authorization": f"Bearer {key}"}, **kwargs,
            )
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError):
        raise ValueError("KIE response unavailable. A submitted creation may still be running; do not resubmit with a new request_key.") from None
    if not isinstance(body, dict) or body.get("code") != 200 or not isinstance(body.get("data"), dict):
        code = body.get("code") if isinstance(body, dict) else None
        safe_code = code if isinstance(code, int) else "invalid_response"
        raise ValueError(f"KIE request failed (code={safe_code}); inspect account or parameters before retrying")
    return body["data"]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_video_models() -> dict:
    """Read-only model catalog. Use recommend_video_model for structured requirement matching; estimate_video_cost for final-input pricing. Call get_video_model_guide(model) next for scenarios, exact usage and complete examples before create_video. Does not spend credits."""
    return {"models": public_catalog(),
            "guide_workflow": "list_video_models → get_video_model_guide(model) → upload actual local images if needed → estimate_video_cost(final input) → create_video once → repeat wait_video_task → deliver_and_finish on success; creation player updates in place. Examples are templates; replace all sample values and honor audio requirements.",
            "selection_guidance": "Respect the requested model. Default to Kling 2.6 for simple 5/10s tasks; choose Kling 3.0 for 3–15s or higher resolution, Wan 3.0/Prime for first/last frames, multimodal references or up to 30s, Wan Flash for single-image 5/10/15s, Kling 4.0 for up to 30s/middle keyframes/HDR, Kling 4.0 Flash for up to 20s at 720p, and HappyWan/Prime for up to 45s or video edit/extend. Kling 4.0/Flash require explicit sound=true because native audio cannot be disabled upstream. These are capability-based choices, not measured quality/cost rankings. Omit duration_seconds/resolution to use model defaults. Never silently substitute a model or submit multiple paid jobs.",
            "audio_default": False,
            "audio_guidance": "默认sound=false；Kling 4.0/Flash无静音开关，需明确接受有声后传true，其余模型保持可选声音。",
            "billing": "Charged directly to server KIE account, not app credits. Price depends on model, duration, resolution and audio; consult provider prices. No automatic paid fallback."}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_video_model_guide(
    model: VideoModel,
    include_examples: Annotated[bool, Field(description="Default true preserves full recipes. Set false for tutorial, capabilities and example_index only; retrieve the chosen case with get_video_model_example.")] = True,
) -> dict:
    """Read the selected model's characteristics, output_spec (resolution tiers, pixel mappings, ratio control, unknown/conflicting sizes), suitable scenarios, supported/unsupported fields and complete upload/create/wait/show examples. Call after list_video_models and before create_video. Read-only: no upload, creation, provider query or credits. Sample paths/URLs/request keys/task IDs must be replaced with actual values; never automatically execute examples or enable audio just to copy one."""
    from services.kie_video_model_guides import model_guide
    guide = model_guide(model)
    if not include_examples:
        guide.pop('examples')
    return guide


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_video_model_example(model: VideoModel, example_id: str) -> dict:
    """Read one detailed scenario from get_video_model_guide.example_index. Returns a Chinese user-request example, input checklist, parameter reasons, ordered tool calls, synthetic response shapes, exact response bindings, recovery branches and result checks. Read-only, no upload, provider query or credits. Replace all placeholders with real inputs/results; never execute examples automatically."""
    from services.kie_video_model_guides import model_example
    return model_example(model, example_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def recommend_video_model(
    task: str,
    operation: Literal['text-to-video', 'image-to-video', 'reference-to-video', 'video-edit', 'video-extend'] | None = None,
    sources: list[VideoSource] | None = None,
    duration_seconds: Annotated[int | None, Field(strict=True)] = None,
    aspect_ratio: Literal['16:9', '9:16', '1:1', '4:3', '3:4', 'adaptive', 'auto', '21:9'] = '16:9',
    resolution: Literal['480p', '720p', '1080p', '4k'] | None = None,
    audio_mode: Literal['none', 'native'] = 'none',
    requested_model: str | None = None,
    priority: Literal['balanced', 'cost', 'speed', 'quality'] = 'balanced',
    dynamic_range: Literal['sdr', 'hdr'] | None = None,
    prompt: str | None = None,
    max_estimated_credits: Annotated[Decimal | None, Field(gt=0, allow_inf_nan=False)] = None,
) -> dict:
    """Read-only recommendation over the current MCP allowlist. Supply explicit operation, source roles/counts and hard requirements; text alone returns needs_info rather than guessing. Respects requested_model; never enables audio, downgrades resolution or submits. Returns matching/excluded reasons, per-model output_expectation (tier, effective ratio, documented size or explicit unknown/conflict), actual input contract, guide/case links and next_call to prepare inputs or estimate final cost. Cost priority needs comparable complete prices. Quality/speed claims remain unverified, not guarantees."""
    return recommend(task, operation, sources, duration_seconds, aspect_ratio, resolution, audio_mode,
                     requested_model, priority, dynamic_range, prompt, max_estimated_credits)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def estimate_video_cost(input: VideoRequest, reference_video_metadata: list[ReferenceVideoMetadata] | None = None) -> dict:
    """Validate the exact final create_video inputs and estimate KIE credits using a versioned public rate table. No upload, network request, balance check, task reservation or generation. Totals are decimal strings, USD is standard reference only; complete means the formula has inputs, not a locked/exact supplier quote. Unknown/stale/conflicting rates, missing durations, fractional rounding and edit(-1) are explicit with null totals. Metadata must bind each exact video URL/index and duration source. Never guess unknown prices. A next_call draft is not authorization; generate a new request_key for a genuinely new creation."""
    try:
        return estimate_request(input, reference_video_metadata)
    except ValueError as error:
        return {'status': 'invalid_input', 'estimated_credits': None, 'estimated_usd': None,
                'reason': str(error), 'next_call': None}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def create_video(
    request_key: str,
    prompt: str,
    model: Annotated[VideoModel, Field(description="先用list_video_models选择模型，再调用get_video_model_guide(model)读取该模型特点、用法和完整案例；按用户需求填写实际参数，不自动执行示例。")] = "kling-2.6/text-to-video",
    duration_seconds: Annotated[int | None, Field(description="Seconds; omit for model default (5 seconds). HappyWan edit requires explicit -1 and is billed on actual duration; other modes use fixed positive seconds. Call list_video_models.")] = None,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4", "adaptive", "auto", "21:9"] = "16:9",
    image_url: Annotated[str | None, Field(description="单张公开HTTPS参考图；作为首帧/参考图，支持情况见模型目录。Kling 4.0 reference接口用reference_image_urls；首帧模式用本字段。图生模型必填；文生模型不支持。")] = None,
    sound: Annotated[bool, Field(description="默认关闭声音（false）。用户需要旁白、对白、音乐、音效或环境声时，主动设置 true，并在 prompt 中描述声音及具体台词；静音或未要求声音时保持 false。开启声音会增加 KIE 费用。 Defaults false. Kling 4.0/Flash cannot mute upstream native audio: false is rejected before payment; true explicitly accepts native audio. Do not enable it for a silent request.")] = False,
    resolution: Annotated[Literal["480p", "720p", "1080p", "4k"] | None, Field(description="Model tier, not fixed pixel dimensions; read output_spec/output_expectation. Omit for default. Kling 2.6 does not accept resolution.")] = None,
    end_image_url: Annotated[str | None, Field(description="Last-frame HTTPS image for Kling 3.0, Kling 4.0 non-Flash keyframe, Wan 3.0/Prime or HappyWan/Prime. Requires image_url except HappyWan supports last-frame-only.")] = None,
    reference_image_urls: Annotated[list[str] | None, Field(description="HTTPS reference images: Wan 3.0/Prime or Kling 4.0 reference up to 10; HappyWan/Prime up to 50. Cannot mix with first/last/middle frames.", max_length=50)] = None,
    reference_video_urls: Annotated[list[str] | None, Field(description="HTTPS video references: Wan 3.0/Prime or Kling 4.0 reference up to 5; HappyWan/Prime up to 10. Input video duration is billable. Cannot mix with first/last/middle frames. Provider validates media duration/size and total-duration limits; see model docs.", max_length=10)] = None,
    reference_audio_urls: Annotated[list[str] | None, Field(description="HTTPS audio references: Wan 3.0/Prime up to 5; HappyWan/Prime up to 10. Not supported on Kling 4.0 via this array. Cannot mix with first/last/middle frames. Output remains silent unless sound=true.", max_length=10)] = None,
    keyframe_urls: Annotated[list[str] | None, Field(description="Up to 8 ordered middle-frame HTTPS images; only kling-4.0/keyframe-to-video, not Flash. Use @keyframe_1 etc. in prompt.", max_length=8)] = None,
    dynamic_range: Annotated[Literal['sdr', 'hdr'] | None, Field(description="Only Kling 4.0 non-Flash. Omit for SDR. HDR needs 1080p/4k, costs extra and uses HEVC/HLG with limited playback compatibility.")] = None,
    reference_task_type: Annotated[Literal['reference', 'edit', 'extend'] | None, Field(description="Only HappyWan/Prime. Omit for reference generation. Edit/extend needs reference_video_urls and aspect_ratio=adaptive. Edit requires explicit duration_seconds=-1 and bills actual duration. Extend returns only the added segment. Input videos also cost credits.")] = None,
    reference_video_metadata: list[ReferenceVideoMetadata] | None = None,
    max_estimated_credits: Annotated[Decimal | None, Field(gt=0, allow_inf_nan=False, description="Optional local-estimate ceiling in KIE credits, not a supplier lock or final-charge guarantee. Unknown/stale/partial or user-declared-duration estimates cannot pass it. Existing same-key tasks still recover.")] = None,
) -> dict:
    """Spend KIE credits to submit one video. Use a unique request_key (8-80 letters/digits/hyphens) for each intended video, reuse it after uncertainty. Server may retry a confirmed transient zero-charge failure up to twice with identical inputs/model; uncertain billing or price blocks retries. Read failure/recovery fields and continue waiting on the same task; never create a replacement. Returns task_id/local_task_id immediately; AUTOMATICALLY call wait_video_task until completed, failed or report_unknown_and_finish, and display the returned video. On interruption, recover with list_video_tasks. Do not end the turn merely because creation returned an ID. The sound argument defaults to false; native-audio-only models reject that default instead of claiming silent output. For requested speech, narration, dialogue, music, effects or ambience, set sound=true and specify the audio and spoken lines in prompt. Otherwise keep sound=false. Audio can increase provider charges. Call estimate_video_cost with final inputs before creating; unknown price is not free. max_estimated_credits is an optional ceiling on a public-rate estimate, not a locked supplier quote. Metadata and budget never go upstream. Call list_video_models for model selection and per-model input limits. Wan 3.0/Prime and HappyWan/Prime accept multimodal references; Kling 4.0 has separate reference and keyframe endpoints; first/last frames cannot mix with reference inputs. sound defaults false. Kling 4.0/Flash reject false because native audio has no upstream off switch; sound=true explicitly accepts native audio. HappyWan edit/extend requires reference videos and adaptive ratio; edit requires explicit duration_seconds=-1. Reference video input duration is also billable. HDR uses HEVC/HLG and may not play on all clients. This tool uses single-shot mode for Kling 3.0 and Wan Flash."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", request_key):
        raise ValueError("request_key must contain 8-80 letters, digits, underscores or hyphens")
    if model not in MODELS:
        raise ValueError('Unsupported model; call list_video_models')
    request = VideoRequest(model=model, prompt=prompt, duration_seconds=duration_seconds,
                           aspect_ratio=aspect_ratio, image_url=image_url, sound=sound, resolution=resolution,
                           end_image_url=end_image_url, reference_image_urls=reference_image_urls,
                           reference_video_urls=reference_video_urls, reference_audio_urls=reference_audio_urls,
                           keyframe_urls=keyframe_urls, dynamic_range=dynamic_range, reference_task_type=reference_task_type)
    params = request.upstream()
    payload = {"model": model, "input": params}
    fingerprint = request_fingerprint(model, params)
    redis = await RedisClient.get_client()
    key = "kie:personal-mcp:create:" + request_key
    # Preserve old Redis guards across rolling upgrades. Old uncertain submissions cannot be recreated.
    legacy = await redis.get(key)
    existing = await store.by_key(request_key)
    if legacy and existing is None:
        previous = json.loads(legacy)
        if previous["fingerprint"] != fingerprint:
            raise ValueError("request_key already belongs to a different request")
        if previous.get("task_id"):
            return {"task_id": previous["task_id"], "reused": True}
        raise ValueError("Previous submission is pending or uncertain. Do not submit again; inspect KIE task history.")
    if existing is not None:
        if existing['fingerprint'] != fingerprint:
            raise ValueError('request_key already belongs to a different request')
        return {**task_view(existing), 'reused': True}
    estimate = estimate_request(request, reference_video_metadata)
    # A creation receipt must never advertise another paid creation as its next step.
    estimate.pop('next_call', None)
    enforce_estimated_budget(estimate, max_estimated_credits)
    callback_base = get_settings().kie_mcp_callback_base_url
    url = urlsplit(callback_base or "")
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("Server callback base must be a public HTTPS origin")
    retry_policy = {k: estimate.get(k) for k in ('status', 'confidence', 'pricing_version', 'expires_at', 'estimated_credits')}
    retry_policy['max_estimated_credits'] = str(max_estimated_credits) if max_estimated_credits is not None else estimate.get('estimated_credits')
    row, created = await store.reserve(request_key, fingerprint, payload, callback_base, retry_policy=retry_policy)
    if not created:
        return {**task_view(row), "reused": True}
    reserved = json.dumps({"fingerprint": fingerprint, "state": "submission_unknown"})
    if not await redis.set(key, reserved, nx=True):
        # Another old worker may have reserved this key; never perform a second POST.
        return {**task_view(row), 'estimate': estimate}
    try:
        data = await kie_request("POST", "createTask", json=row['payload'])
        task_id = data.get("taskId")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
            return {**task_view(row), 'estimate': estimate}
        row = await store.bind(row['id'], task_id)
    except Exception:
        # The durable local ID and callback allow recovery even when the POST response was lost.
        return {**task_view(row), 'estimate': estimate}
    try:
        await redis.set(key, json.dumps({"fingerprint": fingerprint, "task_id": task_id}))
    except Exception as error:
        logger.warning("kie_mcp_legacy_cache_update_failed | error_type={}", type(error).__name__)
    result = {**task_view(row), 'estimate': estimate}
    if row['state'] == 'waiting':
        result['state'] = 'submitted'
    return result



@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_video_task(task_id: str) -> dict:
    """Read the latest committed state of an existing KIE task without creating a new one. MCP Apps receive task event updates; use this as read-only recovery/fallback. Completed tasks include video URLs."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
        raise ValueError("Invalid task_id")
    row = await store.get(task_id)
    if row:
        return task_view(row)
    # Legacy IDs from before durable tracking remain queryable.
    data = await kie_request("GET", "recordInfo", params={"taskId": task_id})
    raw = data.get("resultJson") or "{}"
    try:
        result = json.loads(raw) if isinstance(raw, str) else raw
        urls = result.get("resultUrls", []) if isinstance(result, dict) else []
    except (ValueError, TypeError):
        urls = []
    urls = [u for u in urls if isinstance(u, str) and u.startswith("https://")] if isinstance(urls, list) else []
    return {"task_id": task_id, "state": data.get("state"), "video_urls": urls,
            "failed": data.get("state") == "fail", "credits_consumed": data.get("creditsConsumed"),
            "failure": failure_details(data) if data.get("state") == "fail" else None,
            "recovery": {"status": "legacy_untracked", "automatic_model_switch": False, "stop_reason": "legacy_task_not_retryable"}}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def prepare_video_download(task_id: str, video_index: Annotated[int, Field(ge=0)] = 0) -> dict:
    """App-only, user-click preparation of an existing permanent archive for download. Repairs owned OSS attachment headers while preserving byte ownership/checksums. Never generates or charges KIE. Browser downloads must use the host download capability or local bridge, not a playback-page redirect."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}",task_id):
        raise ValueError("Invalid task_id")
    row=await store.get(task_id)
    if not row:
        raise ValueError("Tracked task unavailable")
    from services.kie_mcp_download import prepare
    return await prepare(row,video_index)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def report_video_playback(task_id: str, capability: str, report: PlaybackObservation) -> dict:
    """App-only client observation. Never changes generation, storage, retries or billing. Capability is issued only in player metadata. Report real HTMLMediaElement state; do not infer loaded state from a server URL."""
    from services.kie_mcp_playback import record
    return await record(task_id, capability, report, store)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_video_playback(task_id: str) -> dict:
    """Read client-reported playback evidence for an existing task, not server generation state. Distinguishes the original creation player from redisplay/unbound players, actual currentSrc vs assigned src, decoder readiness, dimensions, errors, freshness, and an observed preview-to-permanent transition. No report/stale means unknown; never claim the original changed based on another player or use observations to regenerate. Old already-loaded player code cannot report retroactively. This is optional on explicit verification requests and must not delay ordinary successful video delivery."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
        raise ValueError("Invalid task_id")
    row = await store.get(task_id)
    if not row:
        return {"task_id": task_id, "observation_available": False, "reason": "task_not_tracked"}
    from services.kie_mcp_playback import inspect
    return {"local_task_id": str(row['id']), "expected_permanent_urls": row['archived_urls'],
            **await inspect(str(row['id']))}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def recover_video_task(request_key: str) -> dict:
    """Read-only recovery after lost create/wait responses or restart using the ORIGINAL request_key. Never creates. Resume local_task_id; on success deliver and finish. Not found is not proof an in-flight creation failed: retry this read, never invent a key. After three consecutive query failures report temporarily unknown and stop foreground waiting."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", request_key):
        raise ValueError("Invalid request_key")
    row = await store.by_key(request_key)
    if row:
        return task_view(row)
    return {"request_key": request_key, "state": "unknown", "failed": False,
            "next_action": "recover_same_request", "continue_waiting": True,
            "guidance": "No durable receipt yet. Creation may be in flight. Retry this read; never create a replacement.",
            "resume_call": {"tool": "recover_video_task", "arguments": {"request_key": request_key}}}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_video_tasks(
    before: str | None = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> dict:
    """Recover your shared personal-account video tasks across devices/restarts. Use next_cursor for older pages. Resume wait_video_task using task_id; NEVER create again to recover a task. Only new tracked tasks appear; old provider IDs remain directly queryable."""
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be 1–50")
    rows = await store.listing(before, limit)
    return {"tasks": [task_view(row) for row in rows],
            "next_cursor": str(rows[-1]['id']) if len(rows) == limit else None}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def wait_video_task(
    task_id: str,
    wait_seconds: Annotated[int, Field(ge=1, le=40)] = 40,
) -> dict:
    """AUTOMATIC follow-up after create_video: wait up to 40s per call. If continue_waiting=true, call again yourself without asking the user, except stop foreground waiting and report temporarily unknown after three consecutive query/connection errors. Do not interpret wait timeout as generation failure. Never recreate a task. On success deliver returned video URLs and finish immediately without extra queries or analysis; on fail explain the error. Closing a client does not lose server tasks; recover with list_video_tasks."""
    if type(wait_seconds) is not int or not 1 <= wait_seconds <= 40:
        raise ValueError("wait_seconds must be 1–40")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
        raise ValueError("Invalid task_id")
    result = {"task_id": task_id, "state": "unknown", "video_urls": [], "failed": False}
    try:
        async with asyncio.timeout(wait_seconds):
            result = await get_video_task(task_id)
            if result['state'] in ('success', 'fail') or result.get('continue_waiting') is False:
                return {**result, 'continue_waiting': False, 'wait_timed_out': False}
            local_id = result.get('local_task_id')
            if local_id:
                from services.kie_mcp_events import task_updates
                async with aclosing(task_updates(local_id, store, max_seconds=wait_seconds)) as updates:
                    async for update in updates:
                        if update is not None:
                            result = update
                        if result['state'] in ('success', 'fail') or result.get('continue_waiting') is False:
                            return {**result, "continue_waiting": False, "wait_timed_out": False}
            else:
                while result['state'] not in ('success', 'fail'):
                    await asyncio.sleep(10)
                    result = await get_video_task(task_id)
            return {**result, "continue_waiting": result['state'] not in ('success', 'fail'), "wait_timed_out": False}
    except TimeoutError:
        return {**result, "continue_waiting": True, "wait_timed_out": True}
    except Exception:
        return {**result, "continue_waiting": True, "wait_timed_out": False,
                "query_error": "TASK_QUERY_UNAVAILABLE", "next_action": "recover_same_task", "guidance": "Retry the same task read. After three consecutive errors stop foreground waiting and report temporarily unknown; server tracking continues. Never recreate."}


@mcp.resource(PLAYER_URI, name="kie_video_player", mime_type="text/html")
def player_resource() -> str:
    """Player HTML is provided by the metadata-aware resource handler."""
    from services.kie_mcp_player import player_html
    return player_html()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def show_video(task_id: str) -> dict:
    """Display an existing completed video using MCP Apps. Read-only, no generation or credits. Use only for explicit redisplay or clients requiring separate display. Normal success means deliver and finish. If no player appears, show video_urls as normal links; never embed an MP4 as an image. Generated videos can preview before archive completes. The MCP Apps player refreshes via read-only get_video_task; no create calls. Unsupported clients receive ordinary links."""
    result = await get_video_task(task_id)
    return {"task_id": result['task_id'], "local_task_id": result.get("local_task_id"), "state": result.get('state'),
            "video_urls": playable_urls(result.get('video_urls', []), preview=result.get("state")=="success"),
            "fallback_urls": result.get('video_urls', []),
            "storage_state": result.get('storage_state'),
            "archive_recovery": result.get("archive_recovery", {}),
            "storage_next_retry_at": result.get("storage_next_retry_at"),
            "refresh": {"tool": "get_video_task", "task_id": result.get("local_task_id") or result["task_id"],
                        "interval_seconds": 5, "enabled": result.get("state")!="fail" and result.get("storage_state")!="stored"},
            "display_guidance": "MCP Apps player requires client support. If absent, provide a normal fallback_urls link; never claim inline playback was verified."}


class BearerAuth:
    """Fail closed even if the token is absent; never put credentials into URLs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        token = get_settings().kie_mcp_token
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"authorization", b"")
        expected = ("Bearer " + token).encode() if token else b""
        if not token or len(token) < 32 or not secrets.compare_digest(supplied, expected):
            return await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
        # This endpoint is for MCP clients, not cross-origin browser requests.
        if b"origin" in headers:
            return await JSONResponse({"error": "browser_origin_denied"}, status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


authenticated_app = BearerAuth(mcp.streamable_http_app())
