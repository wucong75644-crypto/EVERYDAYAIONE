# Personal KIE video MCP

Endpoint: `https://<existing-app-domain>/api/kie-mcp/` (trailing slash).
The existing backend serves the MCP Streamable HTTP transport through the existing `/api` reverse proxy.

The server reads `KIE_API_KEY` using the existing backend `.env` settings loader.
The controlled release provisions a separate random `KIE_MCP_TOKEN` in that server `.env`
via `deploy/configure-kie-mcp.py`, before service restart. It preserves existing tokens
and all other settings and uses the existing private atomic environment patch helper.
No token means all MCP requests return 401. Browser Origin requests are rejected.
Never commit or print these values. The endpoint is a personal account capability;
it bypasses application users and application credit billing, and spends the server's KIE balance.

Tools:

- `upload_image`: upload actual image bytes through existing OSS storage and return a public HTTPS URL; the local stdio bridge exposes this as `upload_local_image(local_path)`.
- `list_video_models`: six supported model IDs, selection guidance, per-model durations, resolutions, image modes and audio behavior.
- `create_video`: submit one paid job, returning immediately with its task ID.
- `get_video_task`: read cached durable progress and retrieve HTTPS output URLs; old provider IDs remain directly queryable.
- `wait_video_task`: bounded automatic waiting; repeat while `continue_waiting=true`.
- `list_video_tasks`: recover shared personal-account jobs from any authenticated device.

## Model selection and input mapping

Official model contracts checked 2026-11-20. Two families, six model IDs:

| Model | Implemented inputs | Duration | Output resolution | Audio |
| --- | --- | --- | --- | --- |
| `kling-2.6/text-to-video` | Text | 5/10 s | Provider default | Optional |
| `kling-2.6/image-to-video` | Text + one image | 5/10 s | Provider default | Optional |
| `kling-3.0/video` | Text, optional first/last frame; single-shot only | 3–15 s | 720p/1080p/4K | Optional |
| `wan/3-0-video` | Text, first/last frames OR up to 10 images/5 videos/5 audios | 2–30 s | 480p/720p/1080p | Optional |
| `wan/3-0-video-prime` | Wan high-speed variant; same input modes | 2–30 s | 480p/720p/1080p | Optional |
| `wan/2-6-flash-image-to-video` | Text + one image; single-shot mode | 5/10/15 s | 720p/1080p | Optional |

GPT should first call `list_video_models`, honor an explicitly requested model, then
choose according to input type, requested length/resolution and audio. These are
capability-based choices, not benchmarked quality or price rankings. No silent model
fallback and no automatic submission of multiple paid candidates.

Omit `duration_seconds` for 5 seconds on every supported model. Omit
`resolution` for tool defaults (Kling 3.0: 720p; Wan: 1080p). Explicit
unsupported durations, resolutions, image modes or ratios fail before reservation or
provider submission. Kling 2.6 does not expose a resolution parameter here.

The provider-facing video inputs require public HTTPS URLs. Local images can first
be uploaded automatically through the bridge/tool described below. `image_url` is the first frame;
`end_image_url` requires it and is supported only by Kling 3.0 and Wan 3.0/Prime.
For Wan 3.0/Prime, `reference_image_urls`, `reference_video_urls`, and
`reference_audio_urls` cannot be mixed with first/last frames. Wan supports up to
10 images, 5 videos and 5 audio references. Reference durations/total durations,
media sizes and formats are validated by the provider; consult the linked model
docs before selecting material. Wan reference-video duration plus output duration
must not exceed 30 seconds. Automatic duration (-1) is not exposed. Provider image
size and format limits still apply (Kling 2.6: JPEG/PNG, 10 MB). Public URL inputs
are not downloaded or byte-validated by `create_video`; local uploads are verified
by the upload tool. Kling image-to-video outputs follow the first image.

Native multi-shot/element control for Kling 3.0, Wan Flash multi-shot mode and
Wan 3.0 file/link inputs are not exposed in this version.
Local image upload and durable video archival
are described below; legacy provider-only results may still have temporary URLs.

Sound defaults to `sound=false` for **all six model IDs**. The model catalog, server
instructions, tool description and parameter schema tell GPT to leave audio off unless
the user requests it; the server never relies on the provider default. For requested narration, dialogue, music, effects or
ambient sound, GPT should pass `sound=true` and describe the sound and exact lines in
`prompt`. Mapping to upstream parameters:

| Family | Explicit audio flag sent upstream |
| --- | --- |
| Kling | `sound` |
| Wan 3.0 / Prime / 2.6 Flash | `audio` |

The server sends `false` by default even when the provider defaults to `true`. It sends
`true` only when the caller explicitly sets `sound=true`. Audio can increase charges;
consult current provider pricing. Reference audio does not automatically enable output
audio. The unified `resolution` parameter maps to upper-case
`resolution` (e.g. `1080P`) on Wan 3.0; incorrect vendor-specific flags are not forwarded.

A unique caller-supplied `request_key` identifies each intended creation. Redis reserves
it before sending the POST and retains the parameter fingerprint and returned task ID.
A repeated key with the same parameters returns the existing ID. Changed parameters
are rejected. An ambiguous outcome remains blocked rather than spending again; inspect
KIE account task history to reconcile it. Creation is never automatically retried.
These small records have no expiry; Redis persistence is required to preserve this
protection across Redis loss/restarts. Do not clear them to retry an uncertain job.

Deploy through `deploy/release.sh` only. Do not replace another task's pending production
candidate. Validate authentication, MCP initialization and tools/list after release;
these checks must not submit a paid video.

Codex configuration in `~/.codex/config.toml`:

```toml
[mcp_servers.kie_video]
url = "https://<existing-app-domain>/api/kie-mcp/"
bearer_token_env_var = "KIE_MCP_TOKEN"
```

The desktop application must inherit this environment variable; setting it only in
an unrelated terminal is insufficient. Alternatively use an authenticated local stdio
bridge that reads a mode-0600 token file, keeping the credential out of tracked config.
Configure the real endpoint only after deployment and verify with an MCP client.

Protocol references (checked 2026-11-20):

- https://docs.kie.ai/market/kling/text-to-video
- https://docs.kie.ai/market/kling/image-to-video
- https://docs.kie.ai/market/kling/kling-3-0
- https://docs.kie.ai/market/common/get-task-detail
- https://developers.openai.com/codex/mcp

Additional model protocol references (checked 2026-11-20):

- https://docs.kie.ai/market/wan/3-0-video
- https://docs.kie.ai/market/wan/3-0-video-prime
- https://docs.kie.ai/market/wan/2-6-flash-image-to-video

Seedance and PixVerse model creation has been removed from this personal MCP.
Historical tasks from those models remain listable, queryable and playable; no
saved task records or archived videos are deleted. This restriction applies to
this personal MCP only, not the website's separate provider/model configuration.

## Installed desktop connection

For Codex versions without an HTTP credential helper, use `scripts/kie-mcp-bridge.py`
as the stdio command. It forwards the stateless JSON-RPC messages to the HTTPS MCP
endpoint and reads a private 0600 credential file. No credential is embedded in the
script, process arguments, or tracked/global Codex configuration. Redirects are denied
and uncertain requests are never retried. The bridge forwards MCP results/errors
unchanged and carries the negotiated protocol version on subsequent HTTP calls.

Install a copy in `~/.codex/mcp/kie-video/bridge.py`, store the independent MCP token
in `~/.codex/mcp/kie-video/token` (directory 0700, file 0600), then register:

```sh
codex mcp add kie_video -- /usr/bin/python3 /Users/wucong/.codex/mcp/kie-video/bridge.py https://everydayai.com.cn/api/kie-mcp/ /Users/wucong/.codex/mcp/kie-video/token
```

After registration verify initialization, tools/list and list_video_models through
the actual bridge; do not submit a paid generation during deployment checks.

## Local images through existing OSS storage

The updated server provides `upload_image(image_data)`, accepting strict base64 or
an image data URL. The updated local bridge replaces that tool's descriptor with
`upload_local_image(local_path)` only when the server advertises upload support.
Other tool descriptors, player metadata, responses and protocol negotiation remain
unchanged. Older servers therefore do not advertise a nonfunctional local upload.

For a user-provided attachment, call `upload_local_image` with its **actual absolute
path on the bridge's machine**. The bridge reads a regular, non-symlink JPEG, PNG,
GIF or WebP file, at most 10 MiB, and sends its bytes as base64 to `upload_image`.
The model does not transcribe base64, and client file paths are not sent to the server.
The server verifies the actual image and reuses `StorageService.upload_image` →
`OSSService.upload_bytes` → `OSSService.get_url`; it does not create another storage
implementation, require website login, or insert a website asset/credit record.
Storage uses the same synthetic personal-MCP owner as video archival. OSS writes
run in a thread so uploading does not block other backend async work.

The result contains `url`, `content_type`, and `size`. Use that exact returned HTTPS
URL as `image_url`, `end_image_url`, or an item in `reference_image_urls`, preserving
reference order and all model-specific format/count/mode restrictions. An upload
publishes the image at the returned URL and incurs existing storage/traffic costs,
but never calls KIE or spends KIE credits. Upload errors stop this workflow before
video creation; no guessed CDN URL is returned. Uploading again may create a new
OSS object, so retain and reuse a successful upload result. Video creation retains
its existing `request_key` deduplication and no-retry-on-uncertainty rules.

Already-public HTTPS images need no upload. Direct HTTP MCP clients can send real
image bytes to `upload_image`; a remote server cannot read the client's filesystem.
Mac/Windows/Linux stdio users must install the updated bridge on **each device** and
reconnect MCP after the server update. Never assume a chat image preview exposes
an original file: the chat client must supply a readable attachment path on the
bridge host (or actual bytes through its own HTTP integration). If it does not,
report that limitation instead of inventing paths or claiming attachment support.

Validation must distinguish local protocol tests with mocked OSS/KIE from a real
attachment → publicly fetchable OSS image → paid KIE task → completed video check.
Deploy/reconnect alone does not establish client attachment access. No database
migration or new dependency is required for this image-upload capability.

## Shared automatic completion flow (implementation, not yet deployed)

Scope is **one personal identity across the owner's devices**, using the existing
independent MCP credential and KIE balance. This is not multi-user registration or
per-customer billing. The Mac, Windows and other compatible MCP clients access the
same server records and results; no local polling daemon or scheduled task is needed.

New server-side tools:

- `wait_video_task(task_id, wait_seconds=40)`: read/wait only, never creates or charges.
  On `continue_waiting=true`, GPT should automatically call it again in the current
  turn. A bounded wait timeout does not mean provider failure. Show the returned
  video URL when complete; report failures and persistent query outages honestly.
- `list_video_tasks(before, limit=20)`: list the personal account's durable tasks,
  including local/provider IDs, model, prompt preview, status and result links.
  Resume from another device using an existing ID, never by recreating a video.

`create_video` now inserts a durable PostgreSQL record **before** the paid POST.
Each local UUID is sent in a unique callback URL. The request fingerprint and unique
request key prevent duplicate dispatch. The old Redis guards remain in place for
rolling upgrades; legacy uncertain requests are not silently recreated. An uncertain
new POST returns its local task ID so automatic follow-up can continue. Older jobs
remain queryable by provider ID but are not automatically imported into the new list.

`POST /api/kie-mcp-callback/{local_id}` is a bounded, untrusted wake-up hint, **not an
authoritative completion or video URL**. It accepts no request to create a video and
returns no task details. The server verifies results through authenticated KIE
`recordInfo`. For a response-lost submission it binds a callback candidate only if
the provider's stored model, input fields and exact callback URL match the pre-saved
request. The provider task ID must also match the requested ID. An unrelated or
forged callback cannot publish its body/result links. No credential is placed in the
callback URL and no supplier account HMAC setup is required for this verification
strategy. The callback's caller identity itself is not claimed as authenticated.

Two bounded background workers per backend process claim due rows using PostgreSQL
`FOR UPDATE SKIP LOCKED`, a 180-second lease and a fencing token. Work is bounded to
150 seconds; expired/stale workers cannot publish. The workers only query/archive,
never resubmit provider jobs. Missing callbacks are recovered by polling every ten
seconds. Unknown submissions without a verifiable callback stay unknown rather than
being automatically billed again. A process restart releases work via lease expiry.

Successful videos use the existing guarded downloader and verified native video OSS
persistence with a dedicated synthetic personal-MCP owner and deterministic object
keys. They are not added to website user tasks, assets or credit ledgers. If storage
fails, provider success and temporary URLs remain visible with a warning; only
storage is retried. A storage retry never regenerates or charges for another video.
Media bytes and receipt checks use the existing `native_video_storage.persist` path.

Schema: `backend/migrations/379_kie_mcp_video_tasks.sql`. Apply via the controlled
release migration ledger before restarting the new backend. The additive table is
owned by the existing backend role; no public grants. Do not drop it on application
rollback: it preserves pending work, outcomes and request guards. Old code can keep
using the legacy tools; upgrading again resumes saved rows.

Callback origin defaults to `https://everydayai.com.cn`; override
`KIE_MCP_CALLBACK_BASE_URL` for another deployment. The backend lifespan owns the
worker jobs and cancels them on shutdown. Clients do not need a new bridge or token;
after server deployment refresh/reconnect their MCP tools once to discover the two
new tools and updated automatic-follow-up instructions. Normal cross-device task
state/result synchronization then stays entirely server-side.

A closed or interrupted generic MCP chat cannot be forcibly awakened by this server.
The job and archival continue, and the next client session can recover it from the
list. In-turn automatic display depends on the compatible client's model following
the MCP automatic-wait instructions; this does not promise OS push notifications.

Validation uses a fresh local PostgreSQL instance bound only to a private Unix socket;
no production database or paid KIE generation is used. Checks cover concurrent
reservation/lease fencing, callback association/forgery rejection, missing callbacks,
response-lost recovery, archive-only retries, cross-device paging, and bounded waits.

Real generation verification found that OSS `get_object_meta` omits custom owner and
checksum metadata. Native video persistence now uses full `head_object` on all three
receipt paths (new upload, existing-object recovery, and verification). The original
ownership/hash/size checks remain strict. A retry can recover the existing object
without downloading again, overwriting it, or generating another video.

### MCP Apps video player (client validation pending)

`show_video(task_id)` is read-only and never submits a generation. After a successful
wait, call it to present `ui://kie-video/player-v1.html`. The tool descriptor binds
this resource via `_meta.ui.resourceUri`; resources/read returns
`text/html;profile=mcp-app` with CSP allowing only the existing CDN media origin.
The SDK 1.12 adapter preserves resource metadata without upgrading shared backend
dependencies. Existing stdio bridge forwards resource requests unchanged.

The player uses native video controls (play, seek, volume and browser fullscreen
when permitted by the host), no autoplay, no credentials, no external JS, and no
paid tool calls. Only archived HTTPS `/personal/*.mp4` CDN URLs are embedded.
Pending archive and playback errors are explicitly shown. Temporary results remain
available as `fallback_urls` for an ordinary link; never embed an MP4 as a Markdown
image. Save through the opened video's browser controls; cross-origin links do not
guarantee a forced download.

Client support is independent of server protocol validation. Local Codex CLI
0.146.0 reports `enable_mcp_apps` under development and disabled. This alone does
not establish desktop renderer support. Do not claim conversation playback until
the deployed tool is refreshed and the actual client renders the video. Windows
also needs its own visual acceptance check. No client setting is changed by server
installation. Deployment status is tracked by the release result; visual acceptance
remains pending until tested in each client.
