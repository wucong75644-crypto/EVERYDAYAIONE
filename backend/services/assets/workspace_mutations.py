"""Keep website workspace file operations and the employee asset index together."""
from pathlib import Path
from uuid import uuid4

from loguru import logger

from core.db_scope import DatabaseAccessKind, DatabaseScope, _scoped_cursor
from services.workspace_coordination import finish_file_io, workspace_lock


def _reindex(db, ctx, executor, old, new):
    moved = []
    scope = DatabaseScope(str(ctx.user_id), str(ctx.org_id), DatabaseAccessKind.RUNTIME, str(uuid4()))
    with _scoped_cursor(db.pool, scope) as cur:
        cur.execute("""SELECT id, storage_key FROM user_assets a WHERE org_id=%s
                    AND storage_scope='user' AND storage_provider='workspace' AND storage_owner_key=%s
                    AND status='ready' AND (metadata->>'storage_class') IS DISTINCT FROM 'knowledge_private'
                    AND (storage_key=%s OR starts_with(storage_key,%s))
                    AND EXISTS (SELECT 1 FROM user_asset_refs r WHERE r.asset_id=a.id
                                AND r.org_id=a.org_id AND r.actor_user_id=%s)
                    FOR UPDATE""", (ctx.org_id, str(ctx.user_id), old, old + '/', ctx.user_id))
        for row in cur.fetchall():
            key = row['storage_key']
            if new is None:
                # Preserve order references, but free the filename for an unrelated future upload.
                cur.execute("""UPDATE user_assets SET status='deleted',updated_at=now(),
                            storage_key='.deleted/'||id::text WHERE id=%s""", (row['id'],))
            else:
                dest = new + key[len(old):]
                moved.append((key, dest))
                url = executor.get_cdn_url(dest)
                if not url:
                    raise RuntimeError('Missing workspace origin')
                cur.execute("""UPDATE user_assets SET storage_key=%s,workspace_path=%s,
                            name=%s,original_url=%s,download_url=%s,thumbnail_url=NULL,updated_at=now()
                            WHERE id=%s""", (dest, dest, Path(dest).name, url, url, row['id']))
            # Website upload references alone are keyed by a mutable path.
            cur.execute("""UPDATE user_asset_refs SET ref_key='workspace-history:'||id::text
                        WHERE asset_id=%s AND ref_key=%s AND actor_user_id=%s AND org_id=%s""",
                        (row['id'], f'upload:user:{ctx.user_id}:{key}', ctx.user_id, ctx.org_id))

    return moved


async def mutate(db, ctx, executor, action, src, dest=None):
    if not ctx.org_id:
        return await action(src, dest) if dest is not None else await action(src)
    async with workspace_lock(executor.workspace_root, write=True):
        root = Path(executor.workspace_root)
        source = executor.resolve_safe_path(src)
        target = executor.resolve_safe_path(dest) if dest is not None else None
        if target is not None and action == executor.file_move:
            target = target / source.name
        existed = source.exists()
        result = await action(src, dest) if dest is not None else await action(src)
        if existed and not source.exists() and (target is None or target.exists()):
            try:
                moved = await finish_file_io(_reindex, db, ctx, executor, source.relative_to(root).as_posix(),
                                     target.relative_to(root).as_posix() if target is not None else None)
                if target is not None and target.is_dir():
                    from services.file_write_extensions import relocate_object
                    for old, new in moved:
                        await relocate_object(root / old, executor.resolve_safe_path(new),
                                              executor._workspace_base)
            except Exception as exc:
                # Storage already committed. Readers recheck existence and bytes before any use.
                logger.warning('Workspace index update failed | type={}', type(exc).__name__)
        return result
