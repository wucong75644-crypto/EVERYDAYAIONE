"""Desktop access to the employee's existing website workspace."""
import asyncio
import hashlib
import os
from contextlib import asynccontextmanager, suppress
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from uuid import UUID

from core.workspace import resolve_upload_relpath
from services.assets.asset_identity import AssetIdentityError, resolve_asset_identity
from services.desktop_images import _trusted
from services.desktop_inference import InferenceError
from services.desktop_workspace_media import (
    EXTENSIONS, MAX_UPLOAD, MAX_VIDEO, copy_checked, inspect_file, media_slot, thumbnail,
)
from services.desktop_workspace_registry import Registry, public, unavailable
from services.desktop_workspace_snapshots import PrivateSnapshots
from services.file_executor import FileExecutor
from services.workspace_coordination import drain_file_task, finish_file_io as io, workspace_lock


def _chat_grant_seconds(ttl):
    # Align absolute expiry across adjacent GET signatures without storing a
    # grant or extending its lifetime. Leave short grants and edits alone.
    if ttl < 600:
        return ttl
    return ttl - int(time()) % 120


def build_workspace(storage, *, db, settings=None):
    from core.config import get_settings
    from services.oss_service import get_oss_service

    settings = settings or get_settings()
    if (not storage or not getattr(settings, 'file_workspace_enabled', False)
            or not getattr(settings, 'desktop_workspace_enabled', True)):
        return None
    try:
        base = Path(settings.file_workspace_root)
        if not base.is_absolute() or base == Path('/'):
            return None
        return DesktopWorkspace(base, Registry(db), get_oss_service(), storage,
                                chat=getattr(settings, 'desktop_workspace_chat', True),
                                edit=getattr(settings, 'desktop_workspace_edit', True),
                                outputs=getattr(settings, 'desktop_workspace_outputs', True),
                                require_mount=getattr(settings, "is_production", False))
    except Exception:
        return None


class DesktopWorkspace:
    def __init__(self, base, registry, oss, storage, *, require_mount=False,
                 chat=True, edit=True, outputs=True):
        self.chat, self.edit, self.outputs = chat, edit, outputs
        self.base, self.registry, self.oss = Path(base).resolve(), registry, oss
        self.storage, self.require_mount = storage, require_mount
        self.snapshots = PrivateSnapshots(storage.bucket)

    def available(self):
        try:
            return bool(self.base.is_dir() and os.access(self.base, os.R_OK | os.W_OK | os.X_OK)
                        and (not self.require_mount or self.base.is_mount()))
        except OSError:
            return False

    def _executor(self, actor):
        if not self.available():
            raise InferenceError(503, 'workspace_unavailable', '工作区暂不可用')
        executor = FileExecutor(str(self.base), str(UUID(actor.user_id)), str(UUID(actor.org_id)),
                                create_root=False)
        root = Path(executor.workspace_root)
        if root.resolve() != root:
            raise unavailable()
        return executor

    def _path(self, executor, key):
        try:
            path = executor.resolve_safe_path(key)
            if path != Path(executor.workspace_root) / key or Path(key).is_absolute():
                raise unavailable()
            return path
        except (PermissionError, ValueError):
            raise unavailable() from None

    async def list_assets(self, actor, q, sha256, kind, limit, offset):
        from services.desktop_workspace_browse import legacy_assets
        return await legacy_assets(self, actor, q, sha256, kind, limit, offset)

    async def _find(self, actor, asset_id, kind=None):
        from services.desktop_workspace_browse import visible_key
        rows = await io(self.registry.query, actor, asset_id=asset_id, kind=kind)
        if not rows or not visible_key(rows[0]['storage_key']):
            raise unavailable()
        row = rows[0]
        try:
            resolve_asset_identity(original_url=row['original_url'], workspace_path=row['storage_key'],
                                   org_id=actor.org_id, storage_scope='user', storage_owner_key=actor.user_id)
        except AssetIdentityError:
            raise unavailable() from None
        return row

    async def check(self, actor, asset_id, kind):
        await self._find(actor, asset_id, kind)

    @asynccontextmanager
    async def _read(self, actor, asset_id, kind=None, *, edit=False, dimensions=None):
        executor = await io(self._executor, actor)
        async with media_slot(), workspace_lock(executor.workspace_root):
            row = await self._find(actor, asset_id, kind)
            path = await io(self._path, executor, row['storage_key'])
            if not await io(path.is_file):
                raise unavailable()
            mime, size, digest = await io(inspect_file, path, row['media_type'], edit=edit, chat=kind is not None and not edit, dimensions=dimensions)
            if (row['content_sha256'] not in (None, digest) or row['size'] not in (None, size)
                    or row['mime_type'] not in (None, 'application/octet-stream', mime)):
                raise unavailable()
            yield path, size, mime, digest

    async def validate_edit(self, actor, asset_id):
        if not self.edit:
            raise InferenceError(400, 'unsupported_capability', '素材编辑尚未开放')
        # Validate the actual file before reservation, without taking an OSS
        # snapshot until a worker has acquired the employee's shared slot.
        async with self._read(actor, asset_id, 'image', edit=True) as (_, _, _, digest):
            return digest

    async def preview(self, actor, asset_id):
        async with self._read(actor, asset_id) as (path, _, mime, _):
            return await io(thumbnail, path, mime.partition('/')[0])

    async def open_content(self, actor, asset_id):
        async with self._read(actor, asset_id) as (path, size, mime, _):
            return await io(path.open, 'rb'), size, mime

    async def resolve_chat_media(self, actor, asset_id, kind, dimensions):
        return await self.resolve(actor, asset_id, kind, dimensions=dimensions)

    async def resolve(self, actor, asset_id, kind, *, edit=False, expected_sha256=None, dimensions=None):
        if not (self.edit if edit else self.chat):
            raise InferenceError(400, 'unsupported_capability', '素材引用尚未开放')
        # Give the provider a private immutable snapshot, never a mutable website URL.
        async with self._read(actor, asset_id, kind, edit=edit, dimensions=dimensions) as (path, size, mime, digest):
            # Even legacy rows without indexed digests must still reference the
            # exact bytes accepted when queued. Keep the lease through OSS copy.
            if expected_sha256 is not None and digest != expected_sha256:
                raise InferenceError(409, 'asset_changed', '排队期间素材内容已变更')
            try:
                key = await io(self.snapshots.stage, actor, path, size, mime, digest)
            except Exception:
                raise InferenceError(503, 'workspace_unavailable', '素材同步暂不可用') from None
            await self.check(actor, asset_id, kind)
            try:
                ttl = min(self.storage.ttl, 900)
                url = await io(self.storage.bucket.sign_url, 'GET', key,
                               ttl if edit else _chat_grant_seconds(ttl))
                parsed = _trusted(url, {self.storage.host})
            except Exception:
                raise InferenceError(503, 'workspace_unavailable', '素材签发暂不可用') from None
            if parsed.path != '/' + key or not parsed.query:
                raise InferenceError(503, 'workspace_unavailable', '素材签发暂不可用')
            return url

    @staticmethod
    def _ref(actor, kind, order=None, key=None):
        identity = (f'{kind}:{UUID(str(order))}' if order else
                    'upload:' + hashlib.sha256(key.encode()).hexdigest())
        return f'desktop:{actor.org_id}:{actor.user_id}:{identity}'

    async def archived(self, actor, request_id, kind):
        ref = self._ref(actor, kind, request_id)
        return bool(await io(self.registry.query, actor, ref=ref))

    async def archive(self, actor, request_id, kind, payload):
        ref = self._ref(actor, kind, request_id)
        with (BytesIO(payload) if isinstance(payload, bytes) else Path(payload).open('rb')) as source:
            return await self._store(actor, kind, source, ref, order=request_id)

    async def upload(self, actor, key, file):
        name = (file.filename or '').strip()
        if not name or len(name) > 180 or any(c in '/\\' or ord(c) < 32 for c in name):
            raise InferenceError(400, 'invalid_asset', '文件名无效')
        kind = 'video' if name.lower().endswith('.mp4') else 'image'
        return await self._store(actor, kind, file.file, self._ref(actor, kind, key=key),
                                 original=name, declared=file.content_type)

    async def _store(self, actor, kind, source, ref, *, order=None, original=None, declared=None):
        executor = await io(self._executor, actor)
        async with media_slot():
            with TemporaryDirectory() as tmp:
                local = Path(tmp) / 'source'
                maximum = MAX_VIDEO if order and kind == 'video' else MAX_UPLOAD
                await io(copy_checked, source, local, maximum)
                facts = await io(inspect_file, local, kind)
                mime, size, digest = facts
                ext = EXTENSIONS[mime]
                if original and (Path(original).suffix.lower().replace('.jpeg', '.jpg') != ext
                                 or declared not in (None, 'application/octet-stream', mime)):
                    raise InferenceError(400, 'invalid_asset', '文件与声明格式不一致')
                async with workspace_lock(executor.workspace_root, write=True):
                    existing = await io(self.registry.query, actor, ref=ref)
                    if existing:
                        row = existing[0]
                        if row['status'] != 'ready':
                            raise unavailable()
                        if row['content_sha256'] != digest:
                            raise InferenceError(409, 'idempotency_conflict', '同一标识的素材内容不一致')
                        return public(row)
                    publish = asyncio.create_task(self._publish(
                        actor, executor, local, kind, ref, order, original, facts))
                    try:
                        return await asyncio.shield(publish)
                    except asyncio.CancelledError:
                        await drain_file_task(publish)
                        raise

    async def _publish(self, actor, executor, local, kind, ref, order, original, facts, *, destination=None):
        mime, _, digest = facts
        folder = '下载' if order else resolve_upload_relpath(actor.user_id, actor.org_id)
        # Ref keys are tenant scoped. A retry after a failed OSS/registry write
        # reuses the original file only after verifying identical content.
        name = 'XL-' + hashlib.sha256(ref.encode()).hexdigest() + EXTENSIONS[mime]
        rel = destination if destination is not None else f'{folder}/{name}'
        name = Path(rel).name
        target = await io(self._path, executor, rel)
        relative = target.relative_to(self.base).as_posix()
        fresh = not await io(_identical, target, digest)
        # The website must never see a new local file after a failed OSS transfer.
        source = await io(local.rename, local.with_name(name))
        url = await self.oss.sync_workspace_file(source, relative, private=True)
        if not url:
            raise InferenceError(503, 'workspace_unavailable', '工作区同步失败')
        if fresh:
            await io(_publish_file, source, target)
        try:
            result = await io(self.registry.register, actor, ref, order, kind, rel, url,
                              original or name, facts)
        except Exception:
            # Never remove a previous file or one whose transaction may have committed.
            if fresh and not await io(self.registry.query, actor, ref=ref):
                await io(target.unlink, missing_ok=True)
                with suppress(Exception):
                    await self.oss.delete_workspace_object(relative)
            raise
        if kind == 'image':
            # Same optional derivative as the website, not a second source of truth.
            with suppress(Exception):
                await self.oss.sync_workspace_thumbnail(target, relative, private=True)
        return result


def _identical(target, digest):
    if not target.exists():
        return False
    if target.is_file():
        with target.open('rb') as old:
            if hashlib.file_digest(old, 'sha256').hexdigest() == digest:
                return True
    raise InferenceError(409, 'idempotency_conflict', '工作区素材已存在')


def _publish_file(local, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix='.xl-') as tmp:
        stage = Path(tmp) / 'staging'
        with local.open('rb') as source:
            copy_checked(source, stage, MAX_VIDEO)
        os.link(stage, target)
