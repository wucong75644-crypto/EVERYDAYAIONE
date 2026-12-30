"""Read the website's directory tree and bind only selected files to the asset registry."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import stat
from pathlib import Path
from uuid import uuid4

from services.desktop_inference import InferenceError
from services.desktop_workspace_media import EXTENSIONS, inspect_file, media_slot
from services.desktop_workspace_registry import public
from services.file_executor import _BLOCKED_EXTENSIONS, _BLOCKED_NAMES
from services.workspace_coordination import finish_file_io as io, workspace_lock


def visible_key(key: str) -> bool:
    if (not key or key != key.strip() or '\\' in key or ':' in key
            or any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in key)):
        return False
    return all(part and not part.startswith('.') and part.lower() not in _BLOCKED_NAMES
               and part.lower() not in ('staging', 'knowledge-private')
               and Path(part).suffix.lower() not in _BLOCKED_EXTENSIONS for part in key.split('/'))


def normalize_dir(path: str) -> str:
    if path == '.':
        return path
    if not visible_key(path):
        raise InferenceError(400, 'invalid_request', '工作区路径无效')
    return path


def _unavailable(exc):
    raise InferenceError(503, 'workspace_unavailable', '工作区读取失败') from exc


def iter_files(root: Path):
    """Use website search order (directory entries first, then children), without following links."""
    if not root.exists():
        return
    for base, folders, files in os.walk(root, onerror=_unavailable):
        parent = Path(base)
        folders[:] = [name for name in folders if visible_key(name) and not (parent / name).is_symlink()]
        for name in files:
            item = parent / name
            if visible_key(name) and not item.is_symlink() and item.is_file():
                yield item


def _entry(workspace, executor, relpath):
    if not visible_key(relpath):
        return None
    try:
        path = workspace._path(executor, relpath)
        data = path.lstat()
    except FileNotFoundError:
        return None
    except InferenceError as exc:
        if exc.status == 404:
            return None
        raise
    if not stat.S_ISREG(data.st_mode):
        return None
    return path


# System MIME databases differ across hosts. Only use this map for routing,
# never as proof of the original bytes.
_MEDIA_TYPES = {ext: mime for mime, ext in EXTENSIONS.items()} | {'.jpeg': 'image/jpeg'}


def _facts(path, kind):
    mime = _MEDIA_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    if kind in ('image', 'video') and mime in EXTENSIONS:
        facts = inspect_file(path, kind)
        if facts[0] != mime:
            raise InferenceError(400, 'invalid_asset', '素材与文件格式不一致')
        return facts
    with open(path, 'rb', opener=lambda name, flags: os.open(
            name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        return mime, os.fstat(f.fileno()).st_size, hashlib.file_digest(f, 'sha256').hexdigest()


async def ensure(workspace, actor, executor, relpath: str, *, listing=False):
    """Caller holds the workspace lease and media slot. Never re-bind a tombstone or stale ID."""
    registry = workspace.registry
    path = await io(_entry, workspace, executor, relpath)
    if path is None:
        return None
    rows = await io(registry.query, actor, storage_key=relpath)
    row = rows[0] if rows else None
    if not row and await io(registry.occupied, actor, relpath):
        return None
    mime = _MEDIA_TYPES.get(path.suffix.lower())
    kind = row['media_type'] if row else (mime.split('/')[0] if mime in EXTENSIONS else 'file')
    # Older listings on hosts without a WebP mapping registered these as files.
    repair = bool(row and kind == 'file' and mime == 'image/webp'
                  and row['mime_type'] in (None, 'application/octet-stream', mime))
    if repair:
        kind = 'image'
    if not listing and (kind not in ('image', 'video') or mime not in EXTENSIONS):
        return None
    try:
        # Existing entries only require an integrity check while browsing. Re-run
        # full format validation on every deduplication and model use.
        facts = await io(_facts, path, 'file' if listing and row and not repair else kind)
    except InferenceError as exc:
        if exc.code == 'asset_not_found':
            return None
        if exc.code != 'invalid_asset':
            raise
        if not listing:
            return None
        # Website originals outside inference limits remain downloadable.
        kind = 'file'
        facts = await io(_facts, path, kind)
    mime, size, digest = facts
    if row:
        if row['size'] not in (None, size) or row['content_sha256'] not in (None, digest):
            return None
        if repair and kind == 'image':
            if not await io(registry.backfill, actor, row, facts, True):
                return None
            row.update(size=size, content_sha256=digest, mime_type=mime, media_type=kind)
        elif not all(row[k] is not None for k in ('content_sha256', 'size', 'mime_type')):
            if not await io(registry.backfill, actor, row, facts):
                return None
            row.update(size=size, content_sha256=digest, mime_type=row['mime_type'] or mime)
        return row
    url = await io(executor.get_cdn_url, relpath)
    if not url:
        raise InferenceError(503, 'workspace_unavailable', '工作区对象身份暂不可用')
    identity = uuid4().hex
    ref = f"desktop:existing:{actor.org_id}:{actor.user_id}:{identity}"
    await io(registry.register, actor, ref, None, kind, relpath, url, path.name, facts)
    registered = await io(registry.query, actor, storage_key=relpath)
    return registered[0] if registered else None


async def legacy_assets(workspace, actor, q, sha256, kind, limit, offset):
    """Keep the existing flat API. Only return bound files that still exist in this workspace."""
    executor = await io(workspace._executor, actor)
    data = []
    async with workspace_lock(executor.workspace_root), media_slot():
        start = 0
        while len(data) <= limit:
            rows = await io(workspace.registry.query, actor, q=q, sha256=sha256,
                            kind=kind, limit=100, offset=start)
            for row in rows:
                current = await ensure(workspace, actor, executor, row['storage_key'], listing=True)
                if current and current['id'] == row['id']:
                    if offset:
                        offset -= 1
                        continue
                    data.append(public(current))
                    if len(data) > limit:
                        break
            if len(rows) < 100:
                break
            start += len(rows)
    return dict(data=data[:limit], has_more=len(data) > limit)


def _entries(target, q):
    if q is None:
        for child in sorted(target.iterdir()):
            if visible_key(child.name) and not child.is_symlink() and (child.is_dir() or child.is_file()):
                yield child
        return
    keyword = q.strip().lower()
    if not keyword:
        yield from sorted(iter_files(target), key=lambda item: int(item.stat().st_mtime), reverse=True)
        return
    for item in iter_files(target):
        if keyword in item.name.lower():
            yield item


def _page(workspace, actor, executor, path, q, limit, cursor):
    root = Path(executor.workspace_root)
    target = workspace._path(executor, path)
    if path == '.' and not root.exists() and cursor is None:
        return []
    if not target.is_dir():
        raise InferenceError(404, 'asset_not_found', '工作区目录不存在')
    scope = json.dumps([actor.org_id, actor.user_id, path, q], ensure_ascii=False).encode()
    entries = []
    for item in _entries(target, q):
        key = item.relative_to(root).as_posix()
        token = hashlib.sha256(scope + b'\0' + key.encode()).hexdigest()
        if cursor is not None:
            if token == cursor:
                cursor = None
            continue
        entries.append((key, item.is_dir(), token))
        if len(entries) > limit:
            break
    if cursor is not None:
        raise InferenceError(400, 'invalid_request', '工作区游标已失效，请刷新目录')
    return entries


async def browse(workspace, actor, *, path, q, limit, cursor):
    path = normalize_dir(path)
    if not 1 <= limit <= 100:
        raise InferenceError(400, 'invalid_request', '分页数量无效')
    executor = await io(workspace._executor, actor)
    items, used, more = [], 0, None
    # Keep generous headroom for JSON escaping and page metadata.
    async with workspace_lock(executor.workspace_root), media_slot():
        await io(workspace.registry.authorize, actor)
        entries = await io(_page, workspace, actor, executor, path, q, limit, cursor)
        for key, is_dir, token in entries[:limit]:
            item = dict(name=Path(key).name, is_dir=is_dir)
            if not is_dir:
                row = await ensure(workspace, actor, executor, key, listing=True)
                if not row:
                    more = token
                    continue
                item.update(asset_id=str(row['id']), size=row['size'], sha256=row['content_sha256'],
                            mime_type=row['mime_type'], source=row['source'])
                if q is not None:
                    item['workspace_path'] = key
            used += len(json.dumps(item, ensure_ascii=True)) + 1
            if used > 1_050_000:
                break
            items.append(item)
            more = token
        else:
            if len(entries) <= limit:
                more = None
    return dict(path=path, items=items, next_cursor=more)
