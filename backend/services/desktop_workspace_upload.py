"""Content-based desktop uploads, serialized with website workspace mutations."""
import asyncio
import hashlib
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from core.workspace import resolve_upload_relpath
from services.desktop_inference import InferenceError
from services.desktop_workspace_browse import ensure, iter_files, normalize_dir, visible_key
from services.desktop_workspace_media import (
    EXTENSIONS, MAX_UPLOAD, copy_checked, inspect_file, media_slot,
)
from services.workspace_coordination import drain_file_task, finish_file_io as io, workspace_lock


def _filename(name):
    if (not isinstance(name, str) or not visible_key(name) or '/' in name
            or len(name.encode('utf-8')) > 248):
        raise InferenceError(400, 'invalid_request', '文件名无效')
    return name


def _validate(sha256, target_dir, name):
    if (not re.fullmatch('[a-f0-9]{64}', sha256)
            or (target_dir is None) != (name is None)):
        raise InferenceError(400, 'invalid_request', '请核对摘要、文件大小或目标目录')
    if target_dir is not None:
        _filename(name)
        return normalize_dir(target_dir)
    return None


def _asset(row):
    return dict(asset_id=str(row['id']), name=row['name'], size=row['size'],
                mime=row['mime_type'], sha256=row['content_sha256'], source=row['source'])


def _target(workspace, executor, folder):
    target = workspace._path(executor, folder)
    try:
        if not stat.S_ISDIR(target.stat().st_mode):
            raise NotADirectoryError
    except FileNotFoundError:
        # A new employee may not yet have a personal folder on the mount.
        if folder != '.':
            raise InferenceError(404, 'asset_not_found', '目标目录不存在') from None
    except NotADirectoryError:
        raise InferenceError(400, 'invalid_request', '目标不是文件夹') from None
    return target


def _matches(path, size, digest):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        with open(path, 'rb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest() == digest
    except FileNotFoundError:
        return False


def _candidates(root, size, digest):
    # Only read equal-length files. The caller holds the employee write lease.
    if not root.exists():
        return
    for path in iter_files(root):
        if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp', '.mp4') and _matches(path, size, digest):
            yield path.relative_to(root).as_posix()


def _collision_ref(workspace, actor, kind, destination, name, digest):
    # Bind a conflict retry to this exact displayed file, original name and bytes.
    key = f'manual\0{destination}\0{name}\0{digest}'
    return workspace._ref(actor, kind, key=key)


async def _existing(workspace, actor, executor, digest, size, folder, name, *, retry=False):
    # Never infer a hit from the registry alone. A website deletion or replacement
    # may have invalidated its entry. Propagate storage and SQL errors to the caller.
    offset = 0
    while True:
        rows = await io(workspace.registry.query, actor, sha256=digest, limit=32, offset=offset)
        for row in rows:
            key = Path(row['storage_key'])
            if folder is not None:
                if key.parent != Path(folder):
                    continue
                # A prior upload of this exact name may have needed a suffix.
                if key.name != name:
                    if not retry:
                        continue
                    ref = _collision_ref(workspace, actor, row['media_type'], key, name, digest)
                    if not await io(workspace.registry.query, actor, ref=ref, asset_id=row['id']):
                        continue
            checked = await ensure(workspace, actor, executor, key.as_posix())
            if checked and checked['size'] == size and checked['content_sha256'] == digest:
                return checked
        if len(rows) < 32:
            break
        offset += len(rows)
    # Legacy website uploads can have no digest or no registry row at all.
    if folder is not None:
        path = await io(_target, workspace, executor, folder)
        if await io(_matches, path / name, size, digest):
            key = (Path(folder) / name).as_posix()
            row = await ensure(workspace, actor, executor, key)
            if row and row['size'] == size and row['content_sha256'] == digest:
                return row
        return None
    paths = _candidates(Path(executor.workspace_root), size, digest)
    while (key := await io(next, paths, None)) is not None:
        row = await ensure(workspace, actor, executor, key)
        if row and row['size'] == size and row['content_sha256'] == digest:
            return row
    return None


async def resolve(workspace, actor, sha256, size, target_dir=None, name=None):
    if type(size) is not int or not 0 < size <= MAX_UPLOAD:
        raise InferenceError(400, 'invalid_request', '请核对文件大小')
    folder = _validate(sha256, target_dir, name)
    executor = await io(workspace._executor, actor)
    async with workspace_lock(executor.workspace_root, write=True), media_slot():
        row = await _existing(workspace, actor, executor, sha256, size, folder, name)
        return _asset(row) if row else None


def _destination(workspace, actor, executor, folder, name):
    # Keep directory uploads under the requested filename when available.
    # Existing files and old IDs, including deleted ones, must never be reused.
    directory = folder or resolve_upload_relpath(actor.user_id, actor.org_id)
    if folder is not None:
        _target(workspace, executor, folder)
    for attempt in range(8):
        candidate = name if not attempt and folder else executor.generate_unique_filename(name)
        rel = (Path(directory) / candidate).as_posix()
        path = workspace._path(executor, rel)
        if not path.exists() and not workspace.registry.occupied(actor, rel):
            return rel
    raise InferenceError(409, 'asset_unavailable', '文件名冲突，请更换名称')


async def upload(workspace, actor, file, sha256, target_dir=None):
    name = _filename(file.filename)
    folder = _validate(sha256, target_dir, name if target_dir is not None else None)
    executor = await io(workspace._executor, actor)
    kind = 'video' if name.lower().endswith('.mp4') else 'image'
    # Take the employee lease before the nonblocking decoder slot. Concurrent
    # requests for the same destination should wait for the original receipt.
    async with workspace_lock(executor.workspace_root, write=True), media_slot():
        with TemporaryDirectory() as tmp:
            local = Path(tmp) / 'source'
            try:
                await io(copy_checked, file.file, local, MAX_UPLOAD)
                mime, size, digest = facts = await io(inspect_file, local, kind)
            except InferenceError as exc:
                if exc.code == 'asset_too_large':
                    raise InferenceError(413, 'file_too_large', '文件超过 32,000,000 字节') from None
                if exc.code == 'invalid_asset':
                    raise InferenceError(400, 'invalid_media', '请检查素材格式和尺寸') from None
                raise
            if (Path(name).suffix.lower().replace('.jpeg', '.jpg') != EXTENSIONS[mime]
                    or file.content_type not in (None, 'application/octet-stream', mime)):
                raise InferenceError(400, 'invalid_media', '文件与声明格式不一致')
            if digest != sha256:
                raise InferenceError(400, 'invalid_request', '素材摘要不匹配')
            row = await _existing(workspace, actor, executor, digest, size, folder, name, retry=True)
            if row:
                return _asset(row)
            destination = await io(_destination, workspace, actor, executor, folder, name)
            ref = workspace._ref(actor, kind, key=str(uuid4()))
            if folder is not None and Path(destination).name != name:
                ref = _collision_ref(workspace, actor, kind, destination, name, digest)
                name = Path(destination).name
            publish = asyncio.create_task(workspace._publish(
                actor, executor, local, kind, ref, None, name, facts, destination=destination))
            try:
                item = await asyncio.shield(publish)
            except asyncio.CancelledError:
                await drain_file_task(publish)
                raise
            return dict(asset_id=item['asset_id'], name=item['name'], size=size,
                        mime=mime, sha256=digest, source='upload')
