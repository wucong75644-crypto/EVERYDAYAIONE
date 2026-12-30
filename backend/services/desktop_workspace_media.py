"""Local, bounded media checks for desktop workspace files. No external readers."""
import hashlib
import io
import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore

from PIL import Image

from services.desktop_images import MAX_PIXELS, MAX_REFERENCE, inspect_image_source, low_memory
from services.desktop_inference import InferenceError
from services.desktop_video_provider import probe_workspace_video
from services.workspace_coordination import finish_file_io

MAX_VIDEO = 100 << 20
MAX_UPLOAD = 32_000_000
MAX_THUMBNAIL = 24 << 10
EXTENSIONS = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'video/mp4': '.mp4'}
_SLOTS = BoundedSemaphore(1)


@asynccontextmanager
async def media_slot():
    if await finish_file_io(low_memory) or not _SLOTS.acquire(blocking=False):
        raise InferenceError(503, 'media_capacity', '素材处理繁忙，请稍后重试')
    try:
        yield
    finally:
        _SLOTS.release()


def inspect_file(path: Path, kind: str, *, edit=False, chat=False, dimensions=None):
    try:
        size = path.stat().st_size
        limit = MAX_VIDEO if kind == 'video' else (MAX_REFERENCE if edit else MAX_UPLOAD)
        if not 0 < size <= limit:
            raise ValueError
        if kind == 'video':
            duration = probe_workspace_video(path, chat=chat)
            if dimensions is not None:
                dimensions.append(duration)
            mime = 'video/mp4'
        elif kind == 'image':
            formats = ('JPEG', 'PNG') if edit else ('JPEG', 'PNG', 'WEBP')
            mime = inspect_image_source(path, 'application/octet-stream', formats=formats,
                                        max_pixels=4_000_000 if chat else MAX_PIXELS, dimensions=dimensions)
        else:
            raise ValueError
        with path.open('rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        return mime, size, digest
    except FileNotFoundError:
        raise InferenceError(404, 'asset_not_found', '素材不可用') from None
    except Exception:
        code = 'invalid_media' if chat or edit else 'invalid_asset'
        raise InferenceError(400, code, '素材格式、大小或内容不符合要求') from None


def _jpeg(image):
    # Encode derivatives only. Never touch the original file or inference bytes.
    image.thumbnail((360, 360))
    rgb = image.convert('RGB')
    rgb.info.clear()
    for side, quality in ((360, 82), (256, 72), (160, 65), (96, 55)):
        rgb.thumbnail((side, side))
        output = io.BytesIO()
        rgb.save(output, 'JPEG', quality=quality)
        if output.tell() <= MAX_THUMBNAIL:
            return output.getvalue()
    raise InferenceError(503, 'thumbnail_unavailable', '缩略图暂不可用')


def thumbnail(path, kind):
    if kind == 'video':
        cmd = ['ffmpeg', '-nostdin', '-loglevel', 'error', '-protocol_whitelist', 'file',
               '-max_alloc', '67108864', '-threads', '1', '-f', 'mov', '-enable_drefs', '0',
               '-i', os.fspath(path), '-map', '0:V:0', '-frames:v', '1', '-vf',
               'scale=360:360:force_original_aspect_ratio=decrease', '-f', 'mjpeg', 'pipe:1']
        data = subprocess.run(cmd, check=True, capture_output=True, timeout=8).stdout
        if not data:
            raise InferenceError(503, 'thumbnail_unavailable', '缩略图暂不可用')
        with Image.open(io.BytesIO(data), formats=('JPEG',)) as image:
            return _jpeg(image)
    with Image.open(path, formats=('JPEG', 'PNG', 'WEBP')) as image:
        return _jpeg(image)


def copy_checked(source, target, limit):
    source.seek(0)
    size = 0
    with target.open('xb') as out:
        while chunk := source.read(256 << 10):
            size += len(chunk)
            if size > limit:
                raise InferenceError(413, 'asset_too_large', '素材过大')
            out.write(chunk)
