"""Explicit KIE video contracts; new Kling/HappyWan schemas checked 2026-12-11."""
import re
from typing import Literal
from urllib.parse import urlsplit

VideoModel = Literal[
    "kling-2.6/text-to-video", "kling-2.6/image-to-video", "kling-3.0/video",
    "wan/3-0-video", "wan/3-0-video-prime", "wan/2-6-flash-image-to-video",
    "kling-4.0/reference-to-video", "kling-4.0/keyframe-to-video",
    "kling-4.0/flash-reference-to-video", "kling-4.0/flash-keyframe-to-video",
    "happywan/video", "happywan/video-prime",
]

_BASE = ["16:9", "9:16", "1:1"]
_WAN_RATIOS = _BASE + ["4:3", "3:4", "adaptive"]
_KLING4_RATIOS = _BASE + ["4:3", "3:4", "21:9", "auto"]
CATALOG = {
    "kling-2.6/text-to-video": dict(
        family="kling26", use_for="文生视频；普通5/10秒任务的默认选择", image="none",
        durations=[5, 10], default_duration=5, aspect_ratios=_BASE,
        resolutions=[], prompt_min=1, prompt_max=2500, audio="optional",
        docs="https://docs.kie.ai/market/kling/text-to-video"),
    "kling-2.6/image-to-video": dict(
        family="kling26", use_for="单张商品图/首帧转5/10秒视频", image="required",
        durations=[5, 10], default_duration=5, aspect_ratios=_BASE,
        resolutions=[], prompt_min=1, prompt_max=2500, audio="optional",
        docs="https://docs.kie.ai/market/kling/image-to-video"),
    "kling-3.0/video": dict(
        family="kling30", use_for="3–15秒；可选首尾帧、720p/1080p/4K；此工具仅接入单镜头模式",
        image="optional", end_frame=True,
        durations=list(range(3, 16)), default_duration=5, aspect_ratios=_BASE,
        resolutions=["720p", "1080p", "4k"], default_resolution="720p",
        prompt_min=1, prompt_max=2500, audio="optional",
        docs="https://docs.kie.ai/market/kling/kling-3-0"),
    "wan/3-0-video": dict(
        family="wan3", use_for="Wan标准版；2–30秒；文生/首尾帧或最多10图/5视频/5音频参考",
        image="optional", end_frame=True, reference_images=10, reference_videos=5, reference_audios=5,
        durations=list(range(2, 31)), default_duration=5, aspect_ratios=_WAN_RATIOS,
        resolutions=["480p", "720p", "1080p"], default_resolution="1080p",
        prompt_min=1, prompt_max=20000, audio="optional",
        docs="https://docs.kie.ai/market/wan/3-0-video"),
    "wan/3-0-video-prime": dict(
        family="wan3", use_for="Wan高速版；2–30秒；文生/首尾帧或最多10图/5视频/5音频参考",
        image="optional", end_frame=True, reference_images=10, reference_videos=5, reference_audios=5,
        durations=list(range(2, 31)), default_duration=5, aspect_ratios=_WAN_RATIOS,
        resolutions=["480p", "720p", "1080p"], default_resolution="1080p",
        prompt_min=1, prompt_max=20000, audio="optional",
        docs="https://docs.kie.ai/market/wan/3-0-video-prime"),
    "wan/2-6-flash-image-to-video": dict(
        family="wanflash", use_for="Wan Flash单张商品图转视频；5/10/15秒；本工具使用单镜头模式",
        image="required", durations=[5, 10, 15], default_duration=5, aspect_ratios=_BASE,
        resolutions=["720p", "1080p"], default_resolution="1080p",
        prompt_min=2, prompt_max=1500, audio="optional",
        docs="https://docs.kie.ai/market/wan/2-6-flash-image-to-video"),
}
# These endpoints do not expose a native-audio off switch. Do not forward an
# invented sound/audio field or silently turn a default silent request into audio.
for model, family, flash in (
    ("kling-4.0/reference-to-video", "kling4ref", False),
    ("kling-4.0/keyframe-to-video", "kling4key", False),
    ("kling-4.0/flash-reference-to-video", "kling4ref", True),
    ("kling-4.0/flash-keyframe-to-video", "kling4key", True),
):
    reference = family == "kling4ref"
    CATALOG[model] = dict(
        family=family, use_for=("Kling 4.0 Flash：3–20秒、720p" if flash else "Kling 4.0：3–30秒、最高4K/HDR")
        + ("；文生或图片/视频参考" if reference else "；文生或首帧" if flash else "；文生、首尾帧及最多8张中间关键帧")
        + "；原生音频不可关闭，必须显式sound=true接受",
        image="none" if reference else "optional", end_frame=not reference and not flash,
        keyframes=8 if not reference and not flash else 0,
        reference_images=10 if reference else 0, reference_videos=5 if reference else 0,
        durations=list(range(3, 21 if flash else 31)), default_duration=5,
        aspect_ratios=_KLING4_RATIOS if reference or not flash else [r for r in _KLING4_RATIOS if r != "auto"],
        resolutions=["720p"] if flash else ["720p", "1080p", "4k"], default_resolution="720p",
        hdr=not flash, prompt_min=1, prompt_max=8000, audio="native_requires_opt_in",
        docs="https://docs.kie.ai/market/kling/v4-" + ("flash-" if flash else "")
        + ("reference-to-video" if reference else "keyframe-to-video"),
        reference_guidance=(
            "参考模式只使用reference_image_urls/reference_video_urls，在prompt引用@image_1/@video_1；不接受image_url、end_image_url或keyframe_urls。此版本不开放elements和voices。"
            if reference else
            "Flash关键帧模式只接受image_url作为首帧；不支持尾帧、中间关键帧或参考数组。有首帧时跟随图片比例；无首帧时可文生视频。"
            if flash else
            "标准版关键帧模式使用image_url、end_image_url及最多8张keyframe_urls；不接受参考数组。在prompt引用@first_frame、@keyframe_1、@last_frame。"
        ),
        billing_guidance="参考视频也计费，且规则因接口而异；HDR有附加费用，见模型价格页。",
    )

for model in ("happywan/video", "happywan/video-prime"):
    CATALOG[model] = dict(
        family="happywan", use_for="HappyWan" + (" Prime" if model.endswith("prime") else "")
        + "：2–45秒，最高1080p；文生、首尾帧、50图/10视频/10音频参考、视频编辑/延长",
        image="optional", end_frame=True, end_frame_only=True,
        reference_images=50, reference_videos=10, reference_audios=10,
        durations=list(range(2, 46)), default_duration=5, aspect_ratios=_WAN_RATIOS + ["21:9"],
        resolutions=["480p", "720p", "1080p"], default_resolution="1080p",
        prompt_min=1, prompt_max=20000, audio="optional",
        reference_task_types=["reference", "edit", "extend"],
        docs="https://docs.kie.ai/market/happywan/" + ("video-prime" if model.endswith("prime") else "video"),
        reference_guidance="首尾帧与reference_*互斥；参考素材在prompt按Image1/Video1/Audio1引用。编辑/延长需要参考视频及adaptive比例；编辑显式duration_seconds=-1。",
        billing_guidance="参考视频输入时长和输出时长均计费，合计不得超过90秒；Prime输入/输出单价不同。编辑按实际时长计费。",
    )

MODELS = tuple(CATALOG)


def public_catalog() -> list[dict]:
    from services.kie_video_output_spec import output_spec
    return [{"model": model, **{k: v for k, v in config.items() if k != "family"},
             "guide_tool": {"name": "get_video_model_guide", "arguments": {"model": model}},
             "audio_default": None if config['audio'] == 'native_requires_opt_in' else False,
             "audio_guidance": ("上游原生音频不可关闭；必须显式sound=true接受有声输出，sound=false会在付费前拒绝；不要为静音请求自动启用声音。"
                                if config['audio'] == 'native_requires_opt_in' else
                                "默认sound=false；需要旁白/对白/音乐/音效时传sound=true并在prompt写明"),
             "image_ratio": output_spec(model)["ratio_guidance"],
             "output_spec": output_spec(model),
             "reference_guidance": config.get('reference_guidance', "首尾帧与reference_*互斥；素材尺寸、格式、时长与总时长约束见docs，由供应商校验。自动时长(-1)未开放。"),
             } for model, config in CATALOG.items()]


def validate_url(value: str) -> None:
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Media inputs require public HTTPS URLs without credentials")


def validate_video_capabilities(model, duration, aspect_ratio, image_url=False, sound=False,
                                resolution=None, end_image_url=False, reference_image_urls=0,
                                reference_video_urls=0, reference_audio_urls=0, keyframe_urls=0,
                                dynamic_range=None, reference_task_type=None):
    """Counts/presence only: no fabricated URLs are needed for model selection."""
    if model not in CATALOG:
        raise ValueError('Unsupported model; call list_video_models')
    c = CATALOG[model]
    duration_seconds = duration
    if c['audio'] == 'native_requires_opt_in' and sound is not True:
        raise ValueError('This model cannot disable native audio; explicitly set sound=true only when the user accepts audio')
    if reference_task_type is not None and reference_task_type not in c.get('reference_task_types', []):
        raise ValueError('Unsupported reference_task_type for this model')
    editing = reference_task_type == 'edit'
    if reference_task_type in ('edit', 'extend'):
        if not reference_video_urls or aspect_ratio != 'adaptive':
            raise ValueError('Video edit/extend requires reference_video_urls and aspect_ratio=adaptive')
        if editing and duration_seconds != -1:
            raise ValueError('Video edit requires explicit duration_seconds=-1; billed on actual duration')
    if type(duration) is not int or (duration not in c["durations"] and not (editing and duration == -1)):
        raise ValueError(f"Unsupported duration for {model}; call list_video_models")
    if aspect_ratio not in c["aspect_ratios"]:
        raise ValueError(f"Unsupported aspect_ratio for {model}")
    if resolution is not None and resolution not in c["resolutions"]:
        raise ValueError(f"Unsupported resolution for {model}; call list_video_models")
    if c["image"] == "required" and not image_url:
        raise ValueError("image-to-video requires one public HTTPS image_url")
    if c["image"] == "none" and image_url:
        raise ValueError("Use an image-to-video model for an image reference")
    if end_image_url and (not c.get("end_frame") or not (image_url or c.get('end_frame_only'))):
        raise ValueError("end_image_url needs image_url and a model supporting first/last frames")
    if keyframe_urls and (not c.get('keyframes') or keyframe_urls > c['keyframes']):
        raise ValueError('keyframe_urls requires Kling 4.0 keyframe-to-video and at most 8 middle frames')
    if dynamic_range is not None:
        if not c.get('hdr') or dynamic_range not in ('sdr', 'hdr'):
            raise ValueError('dynamic_range is supported only by Kling 4.0 (non-Flash)')
        if dynamic_range == 'hdr' and (resolution or c['default_resolution']) not in ('1080p', '4k'):
            raise ValueError('HDR requires 1080p or 4k resolution')
    references = {"reference_image_urls": (reference_image_urls, "reference_images"),
                  "reference_video_urls": (reference_video_urls, "reference_videos"),
                  "reference_audio_urls": (reference_audio_urls, "reference_audios")}
    for field, (urls, limit_key) in references.items():
        if urls:
            limit = c.get(limit_key, 0)
            if not limit or urls > limit:
                raise ValueError(f"{field} unsupported or exceeds model limit (at most {limit}); call list_video_models")
            if image_url or end_image_url or keyframe_urls:
                raise ValueError("Do not mix reference inputs with first/last frame inputs")


def build_video_input(model: str, prompt: str, duration_seconds: int | None,
                      aspect_ratio: str, image_url: str | None, sound: bool,
                      resolution: str | None, end_image_url: str | None,
                      reference_image_urls: list[str] | None,
                      reference_video_urls: list[str] | None = None,
                      reference_audio_urls: list[str] | None = None,
                      keyframe_urls: list[str] | None = None,
                      dynamic_range: str | None = None,
                      reference_task_type: str | None = None) -> dict:
    if model not in CATALOG:
        raise ValueError("Unsupported model; call list_video_models")
    c = CATALOG[model]
    family = c['family']
    if not prompt.strip() or not c["prompt_min"] <= len(prompt) <= c["prompt_max"]:
        raise ValueError(f"prompt length must be {c['prompt_min']}–{c['prompt_max']} for {model}")
    duration = c["default_duration"] if duration_seconds is None else duration_seconds
    validate_video_capabilities(model, duration, aspect_ratio, bool(image_url), sound, resolution,
                                bool(end_image_url), len(reference_image_urls or []),
                                len(reference_video_urls or []), len(reference_audio_urls or []),
                                len(keyframe_urls or []), dynamic_range, reference_task_type)
    references = {"reference_image_urls": (reference_image_urls, "reference_images"),
                  "reference_video_urls": (reference_video_urls, "reference_videos"),
                  "reference_audio_urls": (reference_audio_urls, "reference_audios")}
    for url in [image_url, end_image_url, *(reference_image_urls or []),
                *(reference_video_urls or []), *(reference_audio_urls or []), *(keyframe_urls or [])]:
        if url is not None:
            validate_url(url)

    params = {"prompt": prompt, "duration": str(duration)}
    if family in ('kling4ref', 'kling4key'):
        params.update(duration=duration, resolution=resolution or c['default_resolution'])
        if c.get('hdr'):
            params['dynamic_range'] = dynamic_range or 'sdr'
        if family == 'kling4ref':
            params['aspect_ratio'] = aspect_ratio
            if reference_image_urls:
                params['image_urls'] = reference_image_urls
            if reference_video_urls:
                params.update(video_urls=reference_video_urls, keep_original_sound=False)
            valid_mentions = {f'image_{i+1}' for i in range(len(reference_image_urls or []))}
            valid_mentions.update(f'video_{i+1}' for i in range(len(reference_video_urls or [])))
        else:
            # Flash follows a supplied first frame's ratio; its aspect_ratio is text-only.
            if not image_url or c.get('hdr'):
                params['aspect_ratio'] = aspect_ratio
            if image_url:
                params['first_frame_url'] = image_url
            if end_image_url:
                params['last_frame_url'] = end_image_url
            if keyframe_urls:
                params['keyframe_urls'] = keyframe_urls
            valid_mentions = {name for name, url in (('first_frame', image_url), ('last_frame', end_image_url)) if url}
            valid_mentions.update(f'keyframe_{i+1}' for i in range(len(keyframe_urls or [])))
        if any(mention not in valid_mentions for mention in re.findall(r'@([A-Za-z][A-Za-z0-9_]*)', prompt)):
            raise ValueError('Prompt references an undeclared Kling 4.0 material; use @image_1/@video_1 or supplied keyframe names')
    elif family in ("wan3", "happywan"):
        params.update(duration=duration, aspect_ratio=aspect_ratio,
                      resolution=resolution or c["default_resolution"])
        params["audio"] = sound
        params["resolution"] = params["resolution"].upper()
        if image_url:
            params["first_frame_url"] = image_url
        if end_image_url:
            params["last_frame_url"] = end_image_url
        for field, (urls, _) in references.items():
            if urls:
                params[field] = urls
        if family == 'happywan':
            params.update(output_format='mp4', reference_task_type=reference_task_type or
                          ('reference' if any(urls for urls, _ in references.values()) else 'auto'))
    elif family == "wanflash":
        params.update(image_urls=[image_url], audio=sound, multi_shots=False,
                      resolution=resolution or c["default_resolution"])
    else:
        params["sound"] = sound
        if image_url:
            params["image_urls"] = [image_url] + ([end_image_url] if end_image_url else [])
        else:
            params["aspect_ratio"] = aspect_ratio
        if family == "kling30":
            params.update(mode={"720p": "std", "1080p": "pro", "4k": "4K"}[resolution or "720p"], multi_shots=False)
    return params
