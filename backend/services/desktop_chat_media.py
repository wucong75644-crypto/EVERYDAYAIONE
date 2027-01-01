"""Desktop inline media admission. No model calls, network fetches or storage."""
import binascii
import hashlib
import json
from io import BytesIO
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool

from services.desktop_images import inspect_image_source, low_memory
from services.desktop_chat_limits import INLINE_BYTES
from services.desktop_inference import InferenceError
from services.desktop_video_provider import VideoAsset, probe_reference

_SLOTS = BoundedSemaphore(1)
_SLOT_KEY = 'desktop.chat_media_slot'
_MIMES = {
    'image_url': ('image/png', 'image/jpeg', 'image/webp'),
    'video_url': ('video/mp4',),
}


async def admit(scope):
    """Reserve one large body per worker through the final ASGI send or cancellation."""
    if scope.get(_SLOT_KEY):
        return
    if await run_in_threadpool(low_memory) or not _SLOTS.acquire(blocking=False):
        raise InferenceError(503, 'media_capacity', '附件处理繁忙，请稍后重试')
    scope[_SLOT_KEY] = True


def release(scope):
    if scope.pop(_SLOT_KEY, False):
        _SLOTS.release()


def consume_visual(scope, dimensions):
    # Conservative planning estimate only, never a credit or usage calculation.
    if 'desktop.visual_remaining' not in scope:
        return
    cost = 1
    if dimensions:
        if isinstance(dimensions[0], tuple):
            width, height = dimensions[0]
            cost = max(1, min(width // 32 * (height // 32), 2560))
        else:
            # Only duration is known here. Do not assume the provider's sampled frame size.
            cost = max(1, int(dimensions[0]))
    scope['desktop.visual_remaining'] -= cost
    if scope['desktop.visual_remaining'] < 0:
        raise InferenceError(400, 'invalid_media', '历史素材预计超过模型上下文，请减少附件或输出长度')


def _check_file(kind, url, dimensions):
    mime = next((m for m in _MIMES[kind] if url.startswith(f'data:{m};base64,')), None)
    if not mime or not url.isascii():
        raise ValueError('Expected an inline attachment')
    # Use a buffer view instead of splitting the base64 string or decoding twice.
    encoded = memoryview(url.encode('ascii'))[len(f'data:{mime};base64,'):]
    if not encoded or len(encoded) % 4:
        raise ValueError('Invalid base64')
    data = binascii.a2b_base64(encoded, strict_mode=True)
    del encoded
    if not data or len(data) > 3 << 20:
        raise ValueError('Invalid attachment size')
    if kind == 'image_url':
        inspect_image_source(BytesIO(data), mime, formats=('JPEG', 'PNG', 'WEBP'),
                             max_pixels=4_000_000, dimensions=dimensions)
    else:
        dimensions.append(probe_reference(VideoAsset('reference_video', data, mime), chat=True))
    return {'mime': mime, 'sha256': hashlib.sha256(data).hexdigest()}


def _fingerprints(parts, scope):
    # Replace URLs only in the ledger's private copy. The provider gets the
    # original validated data URIs. Never stringify the full media for billing.
    try:
        checked = {}
        for part in parts:
            kind = part['type']
            key = kind, part[kind]['url']
            if key not in checked:
                dimensions = []
                checked[key] = _check_file(*key, dimensions), dimensions
            part[kind], dimensions = checked[key]
            consume_visual(scope, dimensions)
    except InferenceError:
        raise
    except Exception:
        raise InferenceError(400, 'invalid_media', '请检查附件格式、大小、尺寸和时长') from None


async def billing_payload(scope, body, model):
    payload = body.model_dump(exclude_none=True)
    parts = [p for m in payload['messages'] if isinstance(m.get('content'), list)
             for p in m['content'] if p['type'] in _MIMES]
    if not parts:
        return payload
    if scope.get('desktop.chat_bytes', 0) > INLINE_BYTES and any(
            'url' in part[part['type']] for part in parts):
        raise InferenceError(400, 'invalid_request', '含内联媒体的完整请求不能超过 4 MiB')
    if any(not model.allows_media(p['type']) for p in parts):
        raise InferenceError(400, 'unsupported_capability', '当前模型未开放所需的附件能力')
    limits = model.media_limits()
    for kind, label in (('image', '图片'), ('video', '视频')):
        field = kind + '_url'
        refs = [p[field] for p in parts if p['type'] == field]
        inline_count = sum('url' in ref for ref in refs)
        workspace_count = len(refs) - inline_count
        workspace_max = limits[f'max_workspace_{kind}s']
        inline_max = limits[f'max_inline_{kind}s']
        for mode, count, limit in (('工作区', workspace_count, workspace_max),
                                   ('内联', inline_count, inline_max),
                                   ('合计', len(refs), max(workspace_max, inline_max))):
            if count > limit:
                raise InferenceError(400, 'invalid_media', f'{mode}{label}数量 {count}，允许上限 {limit}')
    # Estimate text and tool arguments separately. Never tokenize data URIs or signed URLs.
    from services.handlers.context_compressor.tokens import estimate_tokens
    tools = json.dumps(payload.get('tools', []), ensure_ascii=False, separators=(',', ':'))
    text_tokens = estimate_tokens(payload['messages']) + estimate_tokens([{'content': tools}])
    # Each occurrence requires at least a visual token, including duplicate IDs.
    # Exact visual tokenization is provider-side. Do not drop or resize user content.
    output = body.max_tokens or body.max_completion_tokens or model.max_output_tokens
    remaining = model.context_window - output - text_tokens - 8 * len(payload['messages'])
    if len(parts) > remaining:
        raise InferenceError(400, 'invalid_media', '历史文本、附件和输出预算预计超过模型上下文，请减少附件或输出长度')
    inline = [p for p in parts if 'url' in p[p['type']]]
    scope['desktop.visual_remaining'] = remaining
    if inline:
        await admit(scope)
        await run_in_threadpool(_fingerprints, inline, scope)
    return payload
