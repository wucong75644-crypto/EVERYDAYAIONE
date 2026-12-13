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
- `list_video_models`: twelve supported model IDs, selection guidance, per-model durations, resolutions, image modes and audio behavior.
- `get_video_model_guide(model, include_examples=true)`: read-only Chinese tutorial, characteristics, suitable scenarios, supported/unsupported fields, prompt guidance, case index and complete recipes. Set `include_examples=false` for focused reading; the default preserves the existing full response.
- `get_video_model_example(model, example_id)`: read-only detailed case from the guide index, including the user request, inputs, parameter explanations, ordered calls, synthetic responses, return-value bindings, recovery branches and result checks.
- `recommend_video_model`: read-only capability matching over the current allowlist, returning selection/exclusion reasons, the actual input contract, guide links and a next call to prepare sources or estimate. Requires explicit operation/structured constraints; no paid LLM routing.
- `estimate_video_cost(input, reference_video_metadata?)`: read-only validation and versioned public-rate estimate for final inputs. Unknown totals are null, never zero or invented.
- `create_video`: submit one paid job, returning immediately with its task ID and a fresh estimate. Optional `max_estimated_credits` rejects uncertain/over-budget new submissions before task reservation or paid POST; same-key existing tasks remain recoverable.
- `get_video_task`: read cached durable progress and retrieve HTTPS output URLs; old provider IDs remain directly queryable.
- `wait_video_task`: bounded automatic waiting; repeat while `continue_waiting=true`.
- `list_video_tasks`: recover shared personal-account jobs from any authenticated device.
- `show_video`: display an existing completed video through the MCP Apps player or return ordinary fallback links.

## Discoverable model guides and executable-input examples

Model documentation is returned through MCP itself; clients do not need to read
this repository or follow a web link to get the supported usage. Discovery is:

1. Call `list_video_models`. Each entry contains its capabilities and a
   `guide_tool` object with `name=get_video_model_guide` and its exact `model` argument.
2. Call that tool for the selected model before creation. It returns characteristics,
   suitable scenarios, differences, supported/unsupported parameters, limitations,
   prompt guidance, audio/billing guidance and model-specific examples.
3. Replace the example placeholders with actual task inputs. Upload local image
   attachments only through `upload_local_image` on the bridge; direct HTTP clients
   must supply actual image bytes to `upload_image`. Videos/audio require existing
   public HTTPS URLs; the local-image uploader cannot upload them.
4. Call `estimate_video_cost` with final actual inputs; explain any uncertainty, then submit `create_video` once, retain its task IDs and request key, repeat
   `wait_video_task` while appropriate, then call `show_video` on success. Never
   regenerate because a bounded wait timed out or a client disconnected.

For example, this is a **read-only** MCP call that retrieves the actual Flash
first-frame guide; it does not upload, submit to KIE or consume credits:

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_video_model_guide","arguments":{"model":"kling-4.0/flash-keyframe-to-video"}}}
```

The catalog remains compact; full recipes are returned only for the selected
model. At this version there are 52 scenarios across all 12 model IDs. Each example
contains discovery calls, local-image preparation steps with exact target argument
paths, any public-media preparation, complete `create_video` tool arguments, and
an estimate step and wait/show follow-up calls. `parameter_usage.supported/unsupported` and capability
limits describe the MCP's actual subset of the provider API.

Examples are **templates**, not pre-approved jobs or live assets. All `example.com`
URLs, `$USER_SELECTED_IMAGE_*_ABSOLUTE_PATH`, `REPLACE_WITH_NEW_REQUEST_KEY` and
`$CREATE_RESULT_TASK_ID` must be replaced. Sound-enabled examples have an explicit
user-audio precondition; a caller must not enable audio simply to copy a recipe.
Video-reference and edit/HDR examples state their additional billing conditions.

Kling 4.0 reference, standard keyframe and Flash keyframe descriptions are distinct:
reference endpoints reject first/last/middle-frame fields; Flash keyframe accepts
only an optional first frame; only standard keyframe supports last/middle frames
and HDR. The guide does not imply that Flash supports those controls. HappyWan
Standard/Prime share input capabilities; neither the guide nor example labels
claim unmeasured account-specific quality, speed or reliability advantages.

Validation exercises every recipe through actual MCP tool argument parsing,
local bridge image reading, existing server upload validation, `create_video`
pre-submit validation and wait/show argument handling. External OSS/KIE calls and
DB/cache are substituted, and completion is simulated. These checks do not prove
example URL reachability, provider generation success, or visual quality.
Separate protocol tests retrieve all 12 complete guides through the stdio → HTTP
path and check that examples and metadata arrive intact without external I/O.

Client refresh/reconnection is required after deployment to discover the new
tool. Instructions guide the client to read it; the server cannot guarantee that
every third-party model will follow prose perfectly. Parameter constraints remain
enforced before paid submission. No new database migration, dependency or bridge
installation is needed for guide discovery.

## Chinese tutorials and detailed cases

Every model guide includes `tutorial.quick_start`, natural-language `how_to_ask`,
reading paths for new users and developers, display guidance, and `example_index`.
For a concise first read:

```json
{"model":"wan/2-6-flash-image-to-video","include_examples":false}
```

Pass those arguments to `get_video_model_guide` (use an exact model ID from the
catalog). Then follow an index entry's exact `detail_tool` call, for example:

```json
{"model":"wan/2-6-flash-image-to-video","example_id":"first-frame"}
```

Pass these arguments to `get_video_model_example`. No upload or paid creation
occurs while reading either tool. Unknown model/case IDs return an error; they
never select another model or execute a fallback.

Each of the 52 cases has `user_request_example`, `input_checklist`, explanations
for every supplied creation parameter, ordered `steps`, `response_bindings`,
`recovery`, and `result_checklist`. Upload responses bind `url` into the exact
scalar/array image argument. Creation responses bind the returned `task_id` into
wait and show calls, including when that ID is a local ID after an uncertain POST.
`steps[].response_example` values are explicitly synthetic, partial structures;
never use their sample IDs/URLs as real results. Replace all template inputs and
inspect actual responses. Existing public images can skip the local upload step;
video/audio references must already have usable public HTTPS URLs.

Recovery covers unreadable/invalid images and OSS failure, invalid create arguments,
unknown submission outcome, bounded wait timeout, query outage, generation failure,
archive pending/retry, disconnected-client recovery through `list_video_tasks`,
and ordinary-link fallback when MCP Apps cannot render. Wait timeout or unknown
submission never authorizes a second paid creation. Archive retries reuse the
existing generated video. Persistent query errors are reported, not treated as
success or a reason to recreate. Keep original request keys and IDs for recovery.

Validation resolves the published bindings with actual upload/create/wait/show
responses for every case, exercises the real reconciliation code with simulated
provider results, and tests the nine original recovery scenarios plus estimate uncertainty for every model. Protocol
checks retrieve all detailed cases via stdio → authenticated HTTP without losing
content. External OSS/KIE, archive I/O and durable DB/cache are substituted: these
tests do not prove paid provider success, real-media compatibility, refund behavior
or rendering in every client. No automatic workflow executor or new UI dependency
is introduced; instructions guide the client and existing server guards enforce
submission constraints. Prompt menus remain an optional future enhancement.

## Model recommendation and public-rate estimates

Use `recommend_video_model` when no exact model was chosen, or to validate a named
model against structured requirements. Supply `task`, an explicit `operation`,
source roles/counts, desired duration/resolution/aspect/audio and optional
`requested_model`, `dynamic_range`, `priority` and `max_estimated_credits`.
`prompt` is the actual generation prompt; if omitted the unchanged task text is
used. The server does not guess hard requirements from prose or call another LLM.

The result distinguishes `selected`, `needs_info`, `no_match` and
`incompatible_requested_model`; it lists candidates, exclusions and unverified
requirements. An explicit incompatible/removed model is never silently replaced.
Source descriptors can omit URLs while preparing a task; this yields a case link
and media-to-argument bindings, never invented executable URLs. When actual URLs
are supplied the returned `next_call` is a validated `estimate_video_cost` call.
No recommendation executes a paid job. Speed uses the supplier's Flash/high-speed
positioning only; quality/performance rankings are not fabricated. Cost preference
requires complete, current prices and a comparable output tier. Unknown prices
cannot establish a cheapest-model claim.

Example: after uploading the actual product photo, pass these arguments to
`recommend_video_model` (the URL below is a placeholder):

```json
{"task":"商品缓慢旋转，保持文字，不添加人物","operation":"image-to-video","sources":[{"type":"image","role":"first_frame","urls":["https://example.com/REPLACE_WITH_UPLOADED_IMAGE.png"]}],"duration_seconds":5,"resolution":"720p","audio_mode":"none","priority":"cost"}
```

`estimate_video_cost` accepts `{ "input": { ...create_video creation fields... },
"reference_video_metadata": [...] }`, without request_key. It shares the actual
request type, `build_video_input`, model defaults and fingerprint with creation.
Extra/unrecognized fields are rejected. Metadata entries are bound to exact video
array positions: `{ "index": 0, "url": "<actual reference_video_urls[0]>",
"duration_seconds": "5", "source": "client_measured" }`. `user_declared` is also
accepted for a conditional estimate, but cannot pass an estimate budget. Neither
source means the server independently decoded the clip. A batch total is not a
per-file duration. No server URL downloading or ffprobe is introduced.

Totals/rates are decimal strings, in **personal KIE credits**, with USD only a
standard $0.005/credit reference; website user credits, profit markups, top-up
bonuses and unverified exchange rates are not mixed in. The estimate includes
normalized upstream inputs, request fingerprint, component breakdown/formula,
confidence, source links, version, verification/expiry times, missing inputs and
warnings. Status `complete` means the public formula has all its inputs; it is
not an exact supplier quote, reservation, locked price or final charge guarantee.
Actual output duration and supplier rounding may differ.

`partial`, `unavailable` and runtime `invalid_input` return null totals and no
create next_call. MCP schema/type errors are ordinary tool errors. A missing input
video duration, an edit with automatic output duration, fractional-second rounding,
stale price snapshot or missing/conflicting rate is explicitly reported. Do not
fill missing costs with zero, reuse a lower tier or infer an edit's actual duration.
Wan Prime 480p's published credit/USD precision conflict is deliberately unavailable.
Kling reference billing uses output + max(input,output); HDR applies only to output.
HappyWan Prime input and output have distinct rates; a market starting price is
not necessarily the output price. Rates, source links and the seven-day
verification window live in `kie_video_pricing.py`; updating them requires verified
source changes and tests, not a per-request website scrape. The version is
`kie-public-2026-12-11-v1`, verified December 11, expiring December 18 (UTC+08:00).

An estimate's create draft deliberately lacks request_key; the client supplies a
new key for an intended new creation. All 52 detailed cases now publish a
recommendation template and an estimate step, with upload URL bindings into both
estimate and creation inputs. Templates and synthetic responses are not real jobs.

For new submissions, creation recomputes with final actual inputs before task
reservation/KIE POST. `max_estimated_credits`, when set, fails closed on unknown,
stale, partial, user-declared-duration or over-budget estimates. It limits the local
estimate only. Budget/metadata are never forwarded to KIE. Existing same-key tasks
recover without a new estimate budget gate; changed generation inputs still
conflict. Legacy callers without budgets remain callable with an explicit estimate
status/warning; an unknown estimate does not become a false historical quote.
Creation receipts include the new estimate without a second create next_call; no persisted quote history or database
migration is added. Existing task queries retain actual `credits_consumed`.

Tests exercise public-rate tiers, input-video/HDR formulas, routing exclusions,
default normalization, shared fingerprints, request changes, budget refusal,
expiry/conflicts, uncertain submission recovery and all 52 recipes via real MCP.
Read-only protocol tests confirm both new tools and detailed guides survive
stdio → authenticated HTTP without uploads, reservations or paid provider calls.
External KIE/OSS and DB/cache are substituted; actual provider billing and media
quality have not been established by these tests.

## Resolution tiers, ratio control and actual pixel dimensions

Checked against all twelve endpoint schemas on 2026-12-11. `resolution` is a
model-specific output tier/mode, not a universal fixed height or cross-model pixel
size. MCP now returns a shared `output_spec` in catalog entries, model guides,
per-case guide responses and recommendation input contracts. Guide version is 4.
Every detailed case and recommendation candidate has an `output_expectation`;
estimates and new creation receipts also carry it. The actual generation payload,
pricing arithmetic and request fingerprints remain unchanged.

`output_spec` includes supported/default tiers, upstream versus MCP ratio defaults,
ratio-control instructions, evidence links/date, documented size examples,
conflicting claims and explicitly unknown mappings. `output_expectation` separates:

- `resolution_tier`: requested/effective model tier (null for provider-default
  Kling 2.6, where MCP does not expose resolution).
- `aspect_ratio_sent_upstream`: whether this MCP mapping sends the field; sending
  does not prove it applies in that mode.
- `ratio_control`: requested ratio, source frame, adaptive media/intent, or provider
  image behavior that has not been established by the KIE schema.
- `expected_aspect_ratio`, `expected_dimensions`, `dimension_status`: a scoped
  documented example when there is evidence, otherwise null/unknown or conflict.
- `actual_dimensions`: always null in a pre-generation expectation. It is never
  populated from a tier name, invented sample image dimensions or a player size.
- `source_dimensions_reported` and `source_dimensions_verified_by_server`: source
  dimensions supplied by a client are not independent server decoding evidence.
- `ratio_conflict`: a known first-frame ratio differs from the requested fixed
  ratio in a source-controlled mode. The recommendation explains this explicitly;
  it does not silently crop, resize or claim the fixed ratio was satisfied.

| Model interfaces | Resolution / pixel evidence | Ratio behavior in this MCP |
| --- | --- | --- |
| Kling 2.6 text | No resolution parameter; exact output dimensions unspecified | Sends the requested ratio; no other Kling model's size table is assumed |
| Kling 2.6 image | No resolution parameter; exact output size and inheritance details not established by the public KIE input schema | Does not send aspect_ratio; cannot promise that its top-level value forces the image into that ratio |
| Kling 3.0 | 720p→std, 1080p→pro, 4k→4K. std: 1280×720/720×1280/720×720 for 16:9/9:16/1:1; 4K: 3840×2160/2160×3840/2160×2160. Pro square is conflicting, not guessed | Text uses requested ratio; supplied frames auto-adapt; MCP omits aspect_ratio in first-frame mode |
| Wan 2.6 Flash image | Pixel-budget tier. Common 720p examples: 16:9=1280×720, 9:16=720×1280, 1:1=960×960, 4:3=1088×832, 3:4=832×1088. 1080p square example=1440×1440 | Follows the image approximately, with encoder alignment adjustments; MCP does not send aspect_ratio |
| Wan 3.0 / Prime | 480p/720p/1080p tiers; a complete exact pixel matrix is not published in the checked KIE schema | MCP sends fixed/default16:9 or explicit adaptive. Adaptive chooses from media and intent; uploading a frame does not by itself mean our default request is adaptive |
| Kling 4.0 reference | Documented 16:9: 720p=1280×720, 1080p=1920×1080, 4k=3840×2160. Other exact sizes unconfirmed | Sends requested/default16:9; reference images are not first frames. Upstream omission would auto-adapt with references, but MCP sends a value |
| Kling 4.0 keyframe | Same documented 16:9 examples, without extrapolating all other ratios | Text uses requested ratio; frames follow frame geometry. Standard mapping still sends aspect_ratio with frames, but the documented provider behavior only uses it for text-only |
| Kling 4.0 Flash reference | Fixed720p tier; exact width/height matrix not explicitly established by checked endpoint docs | Explicit requested/default16:9; auto is available for references. Do not assume it copies the first reference image |
| Kling 4.0 Flash keyframe | Fixed720p tier; exact dimensions not borrowed from another model | Text uses requested ratio; first-frame mode follows source and MCP omits aspect_ratio |
| HappyWan / Prime | 480p/720p/1080p tiers, exact pixel combinations unconfirmed | MCP sends fixed/default16:9 unless adaptive is explicit; adaptive recommended with frames, required for edit/extend; editing preserves source ratio approximately |

Important evidence boundaries:

- Wan Flash's rule is supported by [Alibaba's image-to-video guide](https://help.aliyun.com/zh/model-studio/image-to-video-guide)
  and the [Wan2.6 Flash common-size table](https://runware.ai/docs/models/alibaba-wan2-6-flash).
  The guide explains approximate total pixel targets and multiples-of-16 alignment;
  this is not imposed on other models. This account's actual 800×800 source →
  720p-tier → 960×960 result corroborates one square case, not every generation.
- [Kling3's official document](https://docs.kie.ai/market/kling/kling-3-0)
  has a real pro-square conflict: its main Pro table says1440×1440, while its
  `mode` schema description says1080×1080. `dimension_status` is
  `conflicting_documentation` and expected size remains null for that combination.
  Do not silently choose one or apply Wan's square mapping.
- [Kling4 keyframe](https://docs.kie.ai/market/kling/v4-keyframe-to-video) and
  [Flash keyframe](https://docs.kie.ai/market/kling/v4-flash-keyframe-to-video)
  make ratio control conditional on the presence of frames. The KIE schema's
  missing/default behavior must not be confused with our explicitly sent defaults.
- [HappyWan](https://docs.kie.ai/market/happywan/video) and
  [Wan3](https://docs.kie.ai/market/wan/3-0-video) document adaptive choices;
  neither gives sufficient evidence for us to copy Wan Flash's exact size matrix.

All52 examples now explain the current model's ratio rule in parameter reasons,
provide its scoped dimension table, and require a post-generation check of actual
width/height, duration and audio. Sample URLs do not establish the samples' shape.
For recommendations, optional existing source width/height metadata can identify a
known standard first-frame ratio; arbitrary ratios or missing dimensions remain
unknown. The recommender does not download/decode media. Cost-priority recommendations explicitly compare named tiers, not equal decoded
pixel dimensions or image quality. No exact-size request, automatic scaling/cropping, new dependency or database migration is introduced.
No new paid generation was needed to verify these metadata/documentation changes.

## Model selection and input mapping

Existing contracts checked 2026-11-20; six new Kling 4.0/HappyWan request schemas checked 2026-12-11. Twelve model IDs:

| Model | Implemented inputs | Duration | Output resolution | Audio |
| --- | --- | --- | --- | --- |
| `kling-2.6/text-to-video` | Text | 5/10 s | Provider default | Optional |
| `kling-2.6/image-to-video` | Text + one image | 5/10 s | Provider default | Optional |
| `kling-3.0/video` | Text, optional first/last frame; single-shot only | 3–15 s | 720p/1080p/4K | Optional |
| `wan/3-0-video` | Text, first/last frames OR up to 10 images/5 videos/5 audios | 2–30 s | 480p/720p/1080p | Optional |
| `wan/3-0-video-prime` | Wan high-speed variant; same input modes | 2–30 s | 480p/720p/1080p | Optional |
| `wan/2-6-flash-image-to-video` | Text + one image; single-shot mode | 5/10/15 s | 720p/1080p | Optional |
| `kling-4.0/reference-to-video` | Text, optional 10 images/5 videos | 3–30 s | 720p/1080p/4K; HDR optional | Native; opt-in required |
| `kling-4.0/keyframe-to-video` | Text, optional first/last frames and 8 middle frames | 3–30 s | 720p/1080p/4K; HDR optional | Native; opt-in required |
| `kling-4.0/flash-reference-to-video` | Text, optional 10 images/5 videos | 3–20 s | 720p only | Native; opt-in required |
| `kling-4.0/flash-keyframe-to-video` | Text, optional single first frame | 3–20 s | 720p only | Native; opt-in required |
| `happywan/video` | Text, first/last frames OR 50 images/10 videos/10 audios; edit/extend | 2–45 s | 480p/720p/1080p | Optional |
| `happywan/video-prime` | Same input modes as HappyWan | 2–45 s | 480p/720p/1080p | Optional |

GPT should first call `list_video_models`, honor an explicitly requested model, then
choose according to input type, requested length/resolution and audio. These are
capability-based choices, not benchmarked quality or price rankings. No silent model
fallback and no automatic submission of multiple paid candidates.

Normal generation defaults to 5 seconds. Default resolution is 720p for Kling
3.0/4.0 and 1080p for Wan/HappyWan. Kling 2.6 has no resolution parameter. Invalid
model/duration/resolution/input combinations fail before reservation or paid POST.

### Image and reference mapping

All provider-facing URLs must be public HTTPS without credentials. Local images
use the existing OSS upload tool; its 10 MiB and JPEG/PNG/GIF/WebP limits remain.
Model-specific format, dimension and media-duration limits still apply. Public URL
inputs are not downloaded or byte-validated by `create_video`; provider validation
remains authoritative for those checks.

- `image_url` is a first frame. Kling 4.0 reference endpoints instead take
  `reference_image_urls`, mapped to upstream `image_urls`.
- `end_image_url` needs a first/last-frame model and first frame; HappyWan/Prime
  also accepts a last frame alone. Flash has no last-frame control.
- `keyframe_urls` contains up to eight ordered middle images, only for non-Flash
  Kling 4.0 keyframe-to-video. Mention supplied images as `@first_frame`,
  `@keyframe_1` etc., `@last_frame`. Undeclared mentions are rejected locally.
- Kling 4.0 reference inputs use `@image_1`/`@video_1`; `reference_video_urls` maps
  to upstream `video_urls`. This version exposes image/video arrays, not provider
  `elements` or `voices`. Its generic audio-reference array is not a Kling voice API.
- HappyWan reference inputs use `Image1`, `Video1`, `Audio1` in array order.
  First/last/middle frames cannot mix with reference arrays.
- Wan 3.0 input video duration plus output must not exceed 30 seconds; HappyWan's
  total must not exceed 90 seconds. Kling reference video limits depend on the
  endpoint (standard: 2–30 s per clip; Flash: 2–20 s combined).

Kling 3.0 element/multi-shot controls, Wan Flash multi-shot controls and Wan 3.0
file/link inputs remain outside this tool's scope. Existing local upload, durable
video archival, history and playback flows are shared by all twelve models.

### Audio, HDR and explicit editing

The tool's `sound` default remains **false**. Kling 2.6/3.0 send `sound`, and
Wan/HappyWan send `audio`, explicitly overriding upstream defaults. Reference audio
alone never enables output sound. For requested audio, pass `sound=true` and describe
the audio/dialogue in the prompt.

Kling 4.0/Flash have **no upstream mute switch**. They reject `sound=false` before
reservation/payment and require explicit `sound=true` accepting native audio. The
tool does not claim silent output, forward an invented sound/audio parameter, strip
audio afterwards, or automatically opt in for a silent user request. Their catalog
uses `audio=native_requires_opt_in` and `audio_default=null`. For reference videos,
`keep_original_sound=false` disables retaining input audio; it is not an off switch
for generated native audio. An explicit model choice must not be silently replaced
when its audio capability conflicts with the user's requirement.

`dynamic_range` is only for non-Flash Kling 4.0. Omit for SDR. HDR requires 1080p or
4K, costs extra and produces HEVC 10-bit HLG, with client-dependent playback. No
silent downgrade is implemented.

HappyWan/Prime accepts `reference_task_type=reference|edit|extend`. Omission uses
reference mode when reference arrays exist, auto for text or first/last frames.
Edit/extend requires reference videos and `aspect_ratio=adaptive`. Edit additionally
requires **explicit** `duration_seconds=-1`; actual duration is billable. Normal
creation/extension accepts fixed positive seconds rather than automatic -1.
Extension returns only the new segment. The tool requests MP4 to keep existing
archival/player behavior compatible.

Reference-video input duration is also billable. HappyWan Prime has separate input
and output rates; Kling video-input formulas differ from output-only billing, and
HDR adds a surcharge. Consult the current price card; no hardcoded price or paid
fallback is used.

A unique caller-supplied `request_key` identifies each intended creation. Redis reserves
it before sending the POST and retains the parameter fingerprint and returned task ID.
A repeated key with the same parameters returns the existing ID. Changed parameters
are rejected. An ambiguous outcome remains blocked rather than spending again; inspect
KIE account task history to reconcile it. An uncertain creation is never automatically resubmitted. Confirmed zero-charge transient failures may be retried by the durable server policy below.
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

New model request schemas (checked 2026-12-11):

- https://docs.kie.ai/market/kling/v4-reference-to-video
- https://docs.kie.ai/market/kling/v4-keyframe-to-video
- https://docs.kie.ai/market/kling/v4-flash-reference-to-video
- https://docs.kie.ai/market/kling/v4-flash-keyframe-to-video
- https://docs.kie.ai/market/happywan/video
- https://docs.kie.ai/market/happywan/video-prime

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
150 seconds; expired/stale workers cannot publish. Workers query/archive existing jobs; only the explicitly gated zero-charge generation recovery policy below may submit another attempt. Missing callbacks are recovered by polling every ten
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

### MCP Apps video player

`create_video` mounts the player immediately and the same frame follows the task.
Success means deliver and finish; do not open another player by default.
`show_video(task_id)` is read-only and is only for explicit redisplay/recovery or
clients requiring separate display. New resources use `ui://kie-video/player-v3.html`. The tool descriptor binds
this resource via `_meta.ui.resourceUri`; resources/read returns
`text/html;profile=mcp-app` with CSP allowing only configured CDN/preview media origins and the task-watch origin.
The SDK 1.12 adapter preserves resource metadata without upgrading shared backend
dependencies. Existing stdio bridge forwards resource requests unchanged.

The player uses native video controls (play, seek, volume and browser fullscreen
when permitted by the host), no autoplay, no account credentials, no external JS,
and no paid tool calls. Known provider previews can load before archived HTTPS
`/personal/*.mp4` CDN addresses replace them in place. Playback errors keep the compact
placeholder; diagnostics remain in tool metadata/client observations. Temporary results
are also available as `fallback_urls` for an ordinary link; never embed an MP4 as a Markdown
image. Save through the opened video's browser controls; cross-origin links do not
guarantee a forced download.

Client support is independent of server protocol validation. Historical CLI feature
flags alone do not establish desktop renderer support. Do not claim conversation playback until
the deployed tool is refreshed and the actual client renders the video. Windows
also needs its own visual acceptance check. No client setting is changed by server
installation. Deployment status is tracked by the release result; visual acceptance
remains pending until tested in each client.


## Safe generation recovery (implemented; pending deployment)

One logical task keeps its request key, model, fingerprint and generation inputs.
The server may perform at most **3 total attempts** (initial + 2 retries), with
30/60-second exponential backoff plus 0–5 seconds jitter. It retries only an
allowlisted transient provider failure after authoritative `recordInfo` confirms
`state=fail`, a matching task ID, and explicit finite **zero credits** on every
previous attempt. Missing, malformed, negative or non-finite charges are unknown,
not zero. Charged attempts, unknown failures, input/media errors, moderation and
account failures stop. No model or prompt substitution occurs.

A complete, non-declared public-rate estimate, matching current pricing version
and unexpired validity, is also required. Its original amount and optional
`max_estimated_credits` ceiling are retained separately from upstream payload.
Unknown/expired prices block retries; the estimate is not a supplier price lock
and `creditsConsumed` remains the authority. Historical tasks without this
snapshot are never automatically retried. Already terminal legacy failures are
not revived by the migration.

The worker checks authoritative failure and billing **again immediately before**
reserving a retry. An atomic, lease-fenced PostgreSQL update records the previous
attempt and changes state to `submission_unknown` **before one POST**. A competing
or stale worker cannot reserve it again. If a worker crashes on either side of
the POST, the submission remains unknown; it is never blindly replayed. A unique
callback UUID per attempt and authoritative callback/input verification allow
recovery. Late callbacks from previous attempts cannot bind a new attempt or
accelerate its backoff. Previous provider IDs remain aliases for the logical task;
clients should keep `local_task_id` as the stable identity. Repeating `create_video`
with the same request key returns that task rather than creating an attempt.

`get_video_task`, `wait_video_task`, creation receipts and task lists expose:

- `failure`: sanitized provider code/message, category, retryability, charge status
  and the attempt number that failed. It remains the last failure while recovery
  runs; it does not mean the current attempt failed. URLs/credential-like text
  are redacted; raw callback messages never establish success, failure or billing.
- `recovery.status`: `monitoring`, `retry_scheduled`, `submission_unknown`,
  `query_retry`, `archive_retry`, `stopped`, or `completed`.
- `attempt_number`, `max_attempts`, `next_retry_at`, `stop_reason`,
  `automatic_model_switch=false`, and previous attempt records.
- `total_credits`: known cumulative provider charges, otherwise null;
  `known_total_credits` is only the known subtotal when billing is incomplete.
  Existing top-level `credits_consumed` continues to describe the active attempt.

`retry_wait` has `failed=false`, `continue_waiting=true`. Clients continue waiting
on the same task. Only terminal `fail` stops automatic waiting. Query failures
retry reads; archive failures retry storage of the same generated bytes, never
POST generation. A terminal failure reports cause, stop reason and known costs,
without promising a refund or asking the client to bypass the policy with a new key.

Migration: `391_kie_mcp_safe_retries.sql` adds recovery metadata and the retry-wait
state to the personal task table. Deploy through the release entry point before
starting this code. Recovery metadata must be retained if rolling back code;
do not drop it or recreate an uncertain attempt. No production migration or paid
failure injection is part of local validation. PostgreSQL integration tests use
a disposable socket-only cluster and a simulated provider with recorded POSTs
and charges. They prove our submission controls, not supplier-side exactly-once
billing or future provider reliability.


## Immediate preview and archive recovery (implemented; pending deployment)

Provider success and temporary result URLs are committed before starting OSS copy,
while retaining the same fenced worker lease. Readers can preview immediately even
if copy hangs or fails. The success/archival states are independent. No new KIE job
or user-credit entry is created for copy, preview, polling or URL replacement.

`show_video` advertises MCP Apps UI metadata and returns preview URLs, fallback
links, stable local task ID, `archive_recovery`, `storage_next_retry_at` and read-only
refresh hints. The player receives task-scoped SSE updates using a short-lived read-only
capability in tool-result `_meta["kie/task-watch"]` (never in model-visible content).
The capability authorizes only one stable local task for one hour; it cannot submit,
retry, upload, list other tasks or spend credits. It is sent in a `text/plain` POST
body with credentials omitted, not in a URL, cookie or account Authorization header.
The fixed watch endpoint accepts credentialless CORS; the main MCP account endpoint
continues rejecting browser origins. CSP `connectDomains` admits only the configured
public callback origin. Unsupported hosts automatically retain read-only tool queries.

After PostgreSQL commit, task binding/state/retry/archive changes publish an opaque
Redis wake-up hint. Each SSE reader subscribes **before** reading the current database
snapshot, re-reads committed rows after hints and checks the database every 10 seconds
to repair missed hints. Forged callbacks never directly publish their body or URLs.
SSE sends heartbeat frames and disables proxy buffering; reconnects use a new snapshot.
There is no claim that every MCP host implements standardized task notifications: this
is the MCP Apps player’s task event stream. `wait_video_task` uses the same event source
and returns immediately on authoritative generation success/final failure; bounded
40-second waits are maximums, not delays. The stdio bridge routes long waits separately
from ordinary queries/resources so they cannot block the player. It never retries a POST.

The player retains a 30-second repair query while streaming, otherwise queries every
5 seconds with error backoff up to 30 seconds. It ignores older timestamped snapshots,
stops after stored **and decoded** media/final generation failure/teardown, and keeps
retry-wait/submission-unknown states loading. Video loading errors are independent of
generation failure: the exact same URL reloads up to five attempts with 1/2/4/8-second
backoff and a 15-second no-frame timeout. This does not create or bill a task. Exhaustion
shows the compact broken-media icon; clicking it or reconnecting the network retries
only playback. Successful identical URLs preserve playback, and address changes retain
position and paused/playing state. Success exposes prior attempt failures only through
attempt history, rather than advertising an old failure as the current generation.


Inline media CSP accepts the owned CDN and the explicitly verified KIE result
origin `https://tempfile.aiquickdraw.com`. No wildcard or dynamic arbitrary origin
is admitted. Other provider domains remain normal HTTPS fallback links until
archival produces an owned CDN URL. Clients must implement MCP Apps; unsupported
hosts receive links, not an assurance that inline playback works. Browser/codec
support is still required (in particular HEVC/HLG varies by client).

`archive_recovery` records failure count/timestamps, safe stage and error code,
retryability, historical recovery time, and an alert state. Download, object
lookup, OSS upload and receipt/content validation are distinguished. Sensitive
source URLs, prompts and exception strings are never put into these alerts.
Transient archive failures back off 15/30/60/... seconds with jitter, capped near
5 minutes. Non-transient failures use a 5-minute retry interval and alert immediately;
transient failures alert after 3 failures or 5 minutes. Successful copy clears the
task's active alert and preserves recovery evidence. An alert does not mean that
video generation failed or authorize generation again.

`KIE_VIDEO_ARCHIVE_ALERT` uses the existing ERROR sink, error-monitor persistence
and administrator WeCom alert routing with the existing 30-minute fingerprint
cooldown. Task-level cooldown is also durable. These notifications use the existing
best-effort monitor, not a new guaranteed-delivery service. `archive_recovery.alert`
records emission intent and task recovery, not confirmed message delivery; global
aggregated error-monitor records remain historical until resolved through its own
workflow. No real administrator message is sent in local tests.

Migration `392_kie_mcp_archive_recovery.sql` adds archive metadata; keep it and the
391 submission guard metadata on rollback. The optional phase hook in the existing
native video storage routine adds observability without changing its download,
no-overwrite, ownership, checksum or receipt behavior.

### Browser verification

The opt-in browser proof uses **official MCP Apps AppBridge 2.0.4**, actual Chrome,
a sandboxed iframe with the declared CSP, real MCP initialize/discovery/resource
and MCP creation/status tool calls against a simulated provider, plus an isolated PostgreSQL worker. Existing generated
MP4s are decoded from temporary and owned CDN addresses; no new generation occurs.
Injected archive failures exercise alert visibility and automatic URL replacement.
The test checks real media dimensions, advancing playback, retained position, exactly one simulated creation per valid scenario, zero actual KIE requests, unchanged credits during archive recovery and stopped polling after storage completion.
This proves interoperability in that host, not inline rendering in every chat app
or the current production chat before deployment.

Run the browser proof after installing test-only `@modelcontextprotocol/ext-apps`,
`esbuild` and `playwright` outside the repo. Set `KIE_PLAYER_NODE_MODULES` to that
installation's node_modules, `KIE_PLAYER_PREVIEW_URL`/`KIE_PLAYER_SAVED_URL` to an
explicitly authorized existing matching MP4 pair, and optionally
`KIE_PLAYER_PROOF_OUTPUT` to a private evidence directory. Run
`pytest tests/test_kie_mcp_player_browser.py` from backend in the project test
environment (Chrome must be installed). The helper creates only a disposable
socket-only PostgreSQL cluster and loopback HTTP host, then closes both. Screenshots
and result JSON are written to the evidence directory. No production credentials,
production writes, live OSS failure injection, or paid KIE requests are used.


### Proportional loading placeholder

The player shows a neutral compact loading placeholder before media metadata is
available, with no native video controls or empty 0:00 bar. `loadedmetadata` sizes
the preview container from actual video width/height; `loadeddata`/`canplay` reveal
the first decoded frame in that same container. Expected tiers and requested ratios
are never presented as measured metadata. Decode errors keep an error placeholder
and ordinary links available.

The default shortest edge is 240 CSS pixels, with the longer edge derived from the media ratio; both shrink to fit host container constraints, preserving aspect ratio with `object-fit: contain`. No forced crop, stretch,
or viewport-height-based feedback loop is introduced. The player continues sending
MCP Apps size-change notifications to its host, which controls the outer chat card.
Reduced-motion preferences disable the loading spinner's animation.

The real-Chrome proof also delays media responses to check placeholder visibility
and hidden video controls, then decodes local test fixtures for 1:1, 16:9 and 9:16
layouts. It verifies bounds and ratio at desktop and 360px browser widths; these
fixtures are not new KIE generations. The existing real-video preview, position
preservation, archive recovery and zero-generation-POST checks still run.


### Creation automatically opens the player

`create_video` and `show_video` now advertise the same UI resource. Creation's UI
visibility is **model-only**, so the app may query `get_video_task` but cannot
initiate another paid creation. In a supporting MCP Apps host the creation call
mounts the iframe; tool-input notifications display a creation placeholder even
before the request returns. Requested aspect ratio can reserve a provisional
placeholder shape; only decoded media metadata establishes actual video geometry.
Partial input is never used to submit or construct a task identity.

The creation receipt supplies `local_task_id`/`task_id` to the existing read-only
refresh flow. No extra `show_video` call is required. Success replaces the same
placeholder with video; terminal provider failure replaces it with a compact broken-image icon, without visible explanatory text or controls. Safe reasons/codes, known costs or explicit unknown billing and recovery stop reasons remain in the MCP task payload. `retry_wait` remains a recovery state and
`submission_unknown` explicitly warns against duplicate creation. A rejected create
tool result displays the error, hides empty controls and does not start polling or
resubmit. A new creation input on a reused app resets previous media/task polling.

Guides and all recipes describe automatic display; `show_video` is an optional
redisplay/recovery or compatibility step, not an instruction the user must give.
Ordinary MCP clients still receive task status/links; hosts that do not implement
MCP Apps cannot be forced to render an iframe.

The browser proof starts from actual `create_video` MCP discovery/registration,
not a pre-reserved task or `show_video`. It calls the real create handler and
PostgreSQL guards against a simulated provider (no KIE network). A delayed simulated
create verifies the placeholder precedes the receipt. Success, terminal generation
failure and pre-submission validation rejection are exercised with no `show_video`
call. Success/failure each submit exactly one simulated request; validation sends
none. Real existing media is decoded for success, archive failure/recovery and
position-preserving URL replacement. No live generation or administrator message
is sent by this test.


### Codex host sizing research (2026-12-12)

No public Codex-wide fixed pixel dimensions for native image thumbnails, video
previews and custom MCP Apps were found in the official guides. These are separate
surfaces: a screenshot rendered as a native chat image is not the same surface as
an iframe-based video player. Screenshot pixel measurements are not CSS-size or
cross-client standards. In particular, **a 240px shortest edge is our chosen fallback, not a claimed Codex standard**.

The public MCP Apps host contract exposes `hostContext.containerDimensions`
(`width`/`maxWidth`, `height`/`maxHeight`), optional safe-area insets and theme.
The player now applies these from `ui/initialize` and
`ui/notifications/host-context-changed`. It preserves the actual video ratio,
subtracts its own padding/visible content from available bounds and reports content
size with `ui/notifications/size-changed`; the host owns the final outer-card layout.
When no stricter host limits exist, compact previews are: 16:9 ≈ 426.67×240,
9:16 ≈ 240×426.67, 1:1 = 240×240 CSS pixels. Narrower/shorter hosts shrink these
proportionally. None of these fallback sizes is presented as an official constant.

Loading and video use the same aspect-ratio container. Generation/creation/decode
failure switches that container to a broken-image icon; no visible reason, fee,
status paragraph, button or spinner is shown in the failed card. Accessible labels
and the underlying task failure/billing data remain available, and recovery never
uses UI code to call create. Archive-only failures can still show the existing
preview while background storage recovers.

Sources:
- https://developers.openai.com/plugins/build/chatgpt-ui
- https://developers.openai.com/plugins/concepts/ui-guidelines
- https://apps.extensions.modelcontextprotocol.io/api/interfaces/app.McpUiHostContext.html

The browser proof verifies fallback dimensions in three orientations, identical
failed-card geometry, icon-only failure, dark host theme and live host-context
updates to a 160×128 container, plus the existing creation/preview/recovery checks.


### Final minimal-frame layout

The confirmed UI uses only the aspect-ratio media frame: no visible header,
explanation, external link row, refresh button or status paragraph in any state.
Loading shows one small spinner inside the frame; failure shows only a broken-image
icon; decoded video fills the frame with native playback controls. Failure/billing
and storage diagnostics remain in MCP responses rather than being expanded in the
card. The default **shortest** side is 240px, so landscape and portrait are symmetric
rotations of the same base size (16:9 ≈ 427×240, 9:16 ≈ 240×427). A host-provided
smaller container or narrow viewport scales both dimensions down together. This
supersedes the earlier 240×320 bounding-box draft.

The player reports its requested width and actual content height via MCP Apps so
auto-sized hosts can grow from square to landscape as well as shrink. CSS keeps
content within hosts that clamp width. The test host implements responsive iframe
limits; assertions cover desktop sizes, narrow viewport, host-context changes and
unchanged failure geometry. Cropped frame screenshots contain no testing header or
empty surrounding page, making previews representative of the actual media frame.

### Native conversation acceptance

Browser regression is supplemental. For an end-to-end acceptance, call the actual
installed MCP creation tool in the current conversation with one authorized request,
record the mounted placeholder before supplier completion, then observe the same
card update and advance playback. Do not substitute an independent browser host, a
screenshot, or `show_video` after success for that sequence. If host access, discovery
refresh or inline rendering prevents observation, retain the saved task and report
that native acceptance is incomplete; never regenerate to recover a missing player.

The no-charge player regression also covers event-stream delivery, query fallback,
first-load media failure recovering at the same URL, stale snapshot rejection, final
failure and unchanged card geometry. Run with `KIE_PLAYER_NODE_MODULES` via
`pytest tests/test_kie_mcp_player_browser.py`; it generates only a local color fixture.

2026-12-12 release verification: the first candidate was safely stopped before remote
mutation (17,766 backend checks passed, two failures). The upload protocol test still
assumed synchronous stdout ordering; it now awaits the corresponding JSON-RPC IDs.
The other failure was the sandbox trace/alarm timeout race outside this change; its
isolated recheck passed and no sandbox code was modified. The 38-check upload/bridge/
reported-timeout recheck passed. A new candidate still requires its own full gate;
these checks do not establish production deployment or native chat acceptance.

### Compact content and host-owned chrome

The resource requests `_meta.ui.prefersBorder=false` and keeps both `html` and `body`
at the video stage’s proportional size. It reports that width and height through
`ui/notifications/size-changed`. The host owns its surrounding title bar, border and
conversation-column layout: this preference does not guarantee a compact host wrapper.
In native conversation testing, the 240px square content still appeared inside a
full-width Codex border when the resource requested `prefersBorder=true`; native
acceptance of the borderless preference remains pending. Do not claim that editing
iframe CSS can force the parent Codex container width or hide its title.

### 完成、素材修复与断线闭环

- `next_action=deliver_and_finish` 是服务端核实后的生成成功：立即交付并结束等待，包括永久归档尚未完成时。不额外查询、不另开播放器、不把可选验片作为交付前置条件。创建卡片继续更新永久地址。
- 创建前保留原 `request_key`。MCP 超时/断线不代表生成失败：调用只读 `recover_video_task(request_key)` 找回本地任务，再等待同一任务。未找到也可能是创建仍在途，不得换 key 创建。连续三次连接/查询失败时，助手结束前台等待，明确“暂时无法确认”，保留恢复标识；后台继续跟踪。客户端离线期间不能保证唤醒对话。
- 明确的图片抓取失败单独分类；仅全部历史费用确认为零、估价仍有效且预算允许时，允许一次素材修复。只读取本 MCP 上传到自有 OSS 的原图，复用现有 KIE 上传通道，不改变图片字节和创作参数。外部图片不自动下载修复，修复失败明确停止。
- 修复后再次核实供应商状态及扣费；通过原任务租约持久预留下一次尝试后，只提交一次。原请求指纹/本地 ID 不变。上传可重复但生成 POST 不重放；POST 结果不明等待对应回调核实。不承诺供应商绝不误计费；本端未知费用或已计费均不重试，不重复派发同一次尝试。

实测 Wan Flash 对不可访问的私有图片可能只返回 `500 Internal Error`，不能仅按错误文本识别素材问题。临时错误经过零扣费/预算门禁后，重试前可对全部属于本 MCP 自有 OSS 的图片做匿名、禁止跳转、限时的访问诊断；仅明确的 401/403/404/410 才触发一次原图转存。普通 500、重定向、网络超时不作为素材拒绝证据，外部地址不参与诊断。诊断状态和修复动作进入同一任务的尝试记录；费用复核和派发锁保持不变。

### 播放器客户端回报（不参与生成决策）

新增 `get_video_playback(task_id)` 只读工具，供用户明确要求核验播放时使用；普通生成成功仍立即交付，不等待观测查询。回报来源是播放器本身，不是服务端把归档状态伪装成客户端状态。

- 原创建结果通过 `_meta.kie/player-report` 给首个播放器分配任务/实例/用途绑定的签名能力；`report_video_playback` 仅向 MCP Apps 暴露。播放器只回传实际 `currentSrc`、已设置的 `src`、readyState/networkState、尺寸、进度、暂停状态、媒体错误和可见性，不采集截图、其他页面、账户密钥或设备身份。
- 媒体事件与 30 秒心跳通过宿主转发回报。只有实际地址属于该任务永久输出、当前地址与设置地址一致、readyState≥2、有有效尺寸且无媒体错误，才报告 `permanent_loaded`。同一实例、同一页面生命周期（document_id）先观察到临时地址解码，再观察到永久地址解码，才记录 `permanent_switch_observed=true`。这证明客户端加载，不等于用户已观看完整视频，也不是宿主的密码学证明。
- 页面重载会生成新的 document_id 并重置切换证据，不能把刷新后的加载冒充自动切换。Redis 原子比较实例、页面生命周期和序号，迟到/重复回报不能覆盖较新状态；每个任务最多保存原框、最新重新展示、最新未绑定实例的回报及原框登记。记录和能力有效期 24 小时，超过 120 秒未更新或已 teardown 标记 stale，不能当作当前状态。Redis 不可用、无回报均明确返回未知，不认定播放失败，不触发重试生成、归档或扣费。
- 新增展示和同键重新创建返回的播放器不替换原实例；只能证明自己加载成功。旧版已加载的框不会自动执行新 JavaScript，历史回报无法补造。旧结果重载后若只能从状态查询获得能力，标记 `unbound`，不能冒充原框或证明历史切换；新版本首次创建的实例才有完整原框归属与切换证据。
- 回传能力只在 `_meta` 中传递，模型侧查询不返回能力。签名有独立用途，不能使用只读 watch 令牌回报，也不能跨任务/跨实例使用。客户端上报始终是观测数据，不能替代供应商核实后的生成/扣费状态。

新版资源地址为 `ui://kie-video/player-v3.html`，避免新框继续复用旧版资源缓存；旧 v1/v2 资源读取仍兼容。已加载的旧页面不能被服务端替换或追溯补造观测。


### 复制视频文件与直接下载

播放器在视频成功后提供两个悬浮小按钮，不增加外围卡片。归档未完成时按钮不可用；准备完成后动作由用户点击触发，不阻塞正常 `deliver_and_finish`，不调用任何生成接口。

- `prepare_video_download(task_id, video_index=0)` 仅向 Apps 暴露，确认永久归档、确定所属任务的 OSS key，复用 `_build_upload_headers` 补齐 `Content-Disposition: attachment`，保留所有自定义元数据，并再次校验归属、SHA-256、大小及源站下载头。新归档上传也复用同一头部函数。补头不重新编码、不下载重传视频，也不声称 CDN 旧缓存立刻失效。
- 新版本地桥在 `tools/list` 中增加 app-only `download_video_file` 和 macOS 专用 `copy_video_file`；只在结果 `_meta.kie/local-file-actions` 宣告本地能力。播放器不依赖 iframe 未必支持的 `tools/list` 调用，不假设远程 MCP 能访问客户端系统剪贴板。
- 本地操作只接受任务 ID/序号，内部只读查询 `get_video_task`，只保存该任务已归档的精确 CDN HTTPS 地址；不接受调用方 URL、输出路径或文件名，不使用供应商临时结果。下载器不携带 MCP 凭据、不跟随跳转，限制大小/时长，流式检查长度与 MP4 文件头，保存 SHA-256 清单，缓存以锁和原子替换共享。既有下载内容不同则拒绝覆盖。
- 下载到 `~/Downloads/Kie Video/`，不打开播放页。复制将已验证的本地 MP4 写入 macOS 文件剪贴板（文件 URL/NSFilenamesPboardType），不是文本链接，不发送消息。缓存保留在 `~/Library/Caches/KieVideo/files/` 供粘贴读取。Windows/Linux 当前仅提供下载，不能冒称已实现文件剪贴板。
- 没有本地桥时，下载仅在宿主声明 `downloadFile` 能力后走标准 `ui/download-file`，使用 CDN `resource_link`；不静默改成打开网页。不能复制文件时按钮禁用并说明原因，不降级成复制链接。宿主拒绝/取消/超时均反馈实际状态。
- 安装仍复制单文件 `scripts/kie-mcp-bridge.py` 到本地配置中的桥路径；已经运行的旧桥进程需重新加载才会宣告新增本地工具。已加载的旧播放器不会凭服务端更新自动变出新按钮。

验证区分：Chrome/官方 AppBridge 验证按钮协议、本地/宿主分支、失败反馈及无页面跳转；本机另用已生成的 25 秒成片通过真实 stdio 桥下载到 Downloads、校验哈希与解码信息、写入系统文件剪贴板，实际粘贴到企微文件传输助手的未发送输入框。所有验证均不提交视频生成。
