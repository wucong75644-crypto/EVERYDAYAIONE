"""Bounded desktop reads. Only the open descriptor is used for digest and bytes."""
import base64
import hashlib
import os
import stat
from threading import Lock

from services.desktop_inference import InferenceError
from services.desktop_workspace_registry import unavailable
from services.workspace_coordination import finish_file_io, workspace_lock

MAX_DOWNLOAD = 128 << 20
CHUNK = 512 << 10
_guard = Lock()
# No file bytes, paths or user identifiers in the cache.
_verified = {}


def _version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read(path, row, offset, limit):
    try:
        with open(path, 'rb', opener=lambda name, flags: os.open(
                name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or row['size'] not in (None, info.st_size):
                raise unavailable()
            if info.st_size > MAX_DOWNLOAD:
                raise InferenceError(413, 'file_too_large', '请从网站下载超过 128 MiB 的文件')
            if offset > info.st_size:
                raise InferenceError(400, 'invalid_request', '分块偏移量超出文件范围')
            version = _version(info)
            digest = row['content_sha256']
            if digest:
                key = (row['id'], digest)
                with _guard:
                    cached = _verified.get(key)
                if cached != version:
                    if hashlib.file_digest(source, 'sha256').hexdigest() != digest:
                        raise unavailable()
                    with _guard:
                        if len(_verified) >= 1024:
                            _verified.pop(next(iter(_verified)))
                        _verified[key] = version
            source.seek(offset)
            data = source.read(limit)
            if _version(os.fstat(source.fileno())) != version:
                raise unavailable()
            return base64.b64encode(data).decode('ascii')
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        raise unavailable() from None
    except OSError:
        raise InferenceError(503, 'workspace_unavailable', '工作区暂不可用') from None


async def read_chunk(workspace, actor, asset_id, offset, limit):
    executor = await finish_file_io(workspace._executor, actor)
    async with workspace_lock(executor.workspace_root):
        row = await workspace._find(actor, asset_id)
        path = await finish_file_io(workspace._path, executor, row['storage_key'])
        data = await finish_file_io(_read, path, row, offset, limit)
        return dict(asset_id=asset_id, offset=offset, data=data)
