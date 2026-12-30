"""Desktop inline media admission. No model calls, network fetches or storage."""
import binascii
import hashlib
from threading import BoundedSemaphore

from starlette.concurrency import run_in_threadpool

from services.desktop_images import checked_image, low_memory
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


def _check_file(kind, url):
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
        checked_image(data, mime, 3 << 20, formats=('JPEG', 'PNG', 'WEBP'), max_pixels=4_000_000)
    else:
        probe_reference(VideoAsset('reference_video', data, mime), chat=True)
    return {'mime': mime, 'sha256': hashlib.sha256(data).hexdigest()}


def _fingerprints(parts):
    # Replace URLs only in the ledger's private copy. The provider gets the
    # original validated data URIs. Never stringify the full media for billing.
    try:
        for part in parts:
            kind = part['type']
            part[kind] = _check_file(kind, part[kind]['url'])
    except Exception:
        raise InferenceError(400, 'invalid_media', '请检查附件格式、大小、尺寸和时长') from None


async def billing_payload(scope, body, model):
    payload = body.model_dump(exclude_none=True)
    parts = [p for m in payload['messages'] if isinstance(m.get('content'), list)
             for p in m['content'] if p['type'] in _MIMES]
    if not parts:
        return payload
    if any(not model.allows_media(p['type']) for p in parts):
        raise InferenceError(400, 'unsupported_capability', '当前模型未开放所需的附件能力')
    if (sum(p['type'] == 'image_url' for p in parts) > 8
            or sum(p['type'] == 'video_url' for p in parts) > 1):
        raise InferenceError(400, 'invalid_media', '全部消息最多包含 8 张图片和 1 个视频')
    inline = [p for p in parts if 'url' in p[p['type']]]
    if inline:
        await admit(scope)
        await run_in_threadpool(_fingerprints, inline)
    return payload
