"""One desktop view of the website's employee workspace and its existing asset references."""
from uuid import UUID

from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
from services.assets.asset_registry import AssetRefDraft, AssetRegistryService, ReadyAssetDraft
from services.desktop_inference import InferenceError
from services.desktop_ledger import DesktopLedger


def public(row):
    return dict(asset_id=str(row['id']), name=row['name'], kind=row['media_type'],
                mime_type=row['mime_type'], size=row['size'], sha256=row['content_sha256'],
                created_at=row['created_at'])


def unavailable():
    return InferenceError(404, 'asset_not_found', '素材不可用')


def _scoped(db, actor):
    return ScopedDatabaseClient(db, DatabaseScope(actor.user_id, actor.org_id,
                                                 DatabaseAccessKind.RUNTIME, actor.request_id))


class Registry:
    def __init__(self, db):
        self.db = db

    def query(self, actor, *, asset_id=None, ref=None, q='', kind=None, sha256=None,
              storage_key=None, limit=1, offset=0):
        sql = """SELECT a.id,a.name,a.media_type,a.mime_type,a.size,a.content_sha256,
                 a.storage_key,a.original_url,a.created_at,a.status,origin.source
                 FROM user_assets a JOIN LATERAL (
                    SELECT r.source_type AS source FROM user_asset_refs r
                    WHERE r.asset_id=a.id AND r.org_id=a.org_id AND r.actor_user_id=%s"""
        params = [actor.user_id]
        if ref:
            sql += ' AND r.ref_key=%s'
            params.append(ref)
        sql += """ ORDER BY r.source_type LIMIT 1
                 ) origin ON TRUE WHERE a.org_id=%s AND a.storage_owner_key=%s
                 AND a.storage_scope='user' AND a.storage_provider='workspace'
                 AND (a.metadata->>'storage_class') IS DISTINCT FROM 'knowledge_private'"""
        params.extend([actor.org_id, actor.user_id])
        if not ref:
            # A tombstone still acknowledges a previously completed archive.
            sql += " AND a.status='ready'"
        if storage_key is not None:
            sql += ' AND a.storage_key=%s'
            params.append(storage_key)
        elif asset_id is None:
            sql += " AND a.media_type IN ('image','video')"
        if asset_id is not None:
            sql += ' AND a.id=%s'
            params.append(UUID(str(asset_id)))
        if kind is not None:
            sql += ' AND a.media_type=%s'
            params.append(kind)
        if sha256 is not None:
            sql += ' AND a.content_sha256=%s'
            params.append(sha256)
        if q:
            sql += ' AND strpos(lower(a.name),lower(%s))>0'
            params.append(q)
        sql += ' ORDER BY a.created_at DESC,a.id DESC LIMIT %s OFFSET %s'
        with _scoped(self.db, actor).transaction() as tx:
            cur = tx._cursor
            DesktopLedger._member(cur, actor)
            cur.execute(sql, (*params, limit, offset))
            return cur.fetchall()

    def authorize(self, actor):
        with _scoped(self.db, actor).transaction() as tx:
            DesktopLedger._member(tx._cursor, actor)

    def occupied(self, actor, storage_key):
        """Include tombstones and protected entries. They must never be re-registered."""
        with _scoped(self.db, actor).transaction() as tx:
            cur = tx._cursor
            DesktopLedger._member(cur, actor)
            cur.execute("""SELECT 1 FROM user_assets WHERE org_id=%s AND storage_owner_key=%s
                        AND storage_scope='user' AND storage_provider='workspace' AND storage_key=%s""",
                        (actor.org_id, actor.user_id, storage_key))
            return cur.fetchone() is not None

    def backfill(self, actor, row, facts, repair_webp=False):
        """Bind missing facts only for the same still-live website object."""
        mime, size, digest = facts
        if repair_webp and (mime != 'image/webp' or row['media_type'] != 'file'):
            return False
        with _scoped(self.db, actor).transaction() as tx:
            cur = tx._cursor
            DesktopLedger._member(cur, actor)
            cur.execute("""UPDATE user_assets a SET content_sha256=%s, size=%s,
                        media_type=CASE WHEN %s THEN 'image' ELSE media_type END,
                        mime_type=CASE WHEN %s THEN 'image/webp' ELSE COALESCE(mime_type, %s) END,
                        updated_at=now()
                        WHERE id=%s AND org_id=%s AND storage_owner_key=%s
                        AND storage_scope='user' AND storage_provider='workspace' AND storage_key=%s
                        AND (NOT %s OR (media_type='file' AND
                             COALESCE(mime_type,'application/octet-stream') IN ('application/octet-stream','image/webp'))
                             OR (media_type='image' AND mime_type='image/webp'
                                 AND content_sha256 IS NOT NULL AND size IS NOT NULL))
                        AND status='ready' AND (content_sha256 IS NULL OR content_sha256=%s)
                        AND (size IS NULL OR size=%s)
                        AND (metadata->>'storage_class') IS DISTINCT FROM 'knowledge_private'
                        AND EXISTS (SELECT 1 FROM user_asset_refs r WHERE r.asset_id=a.id
                                    AND r.org_id=a.org_id AND r.actor_user_id=%s)""",
                        (digest, size, repair_webp, repair_webp, mime, row['id'], actor.org_id,
                         actor.user_id, row['storage_key'], repair_webp, digest, size, actor.user_id))
            return cur.rowcount == 1

    def register(self, actor, ref, order, kind, relpath, url, name, facts):
        mime, size, digest = facts
        draft = ReadyAssetDraft(
            org_id=actor.org_id, storage_scope='user', storage_owner_key=actor.user_id,
            media_type=kind, original_url=url, download_url=url, name=name,
            workspace_path=relpath, mime_type=mime, size=size, content_sha256=digest,
        )
        origin = AssetRefDraft(
            ref_key=ref, actor_user_id=actor.user_id,
            source_type='generated' if order else 'upload',
            source_kind=f'{kind}_task' if order else 'web_upload',
            ref_kind='task' if order else 'upload',
            metadata={'desktop_request_id': str(order), 'result_index': 0} if order else {},
        )
        with _scoped(self.db, actor).transaction() as tx:
            DesktopLedger._member(tx._cursor, actor)
            row = AssetRegistryService(tx).register_ready_asset(draft, origin)['asset']
            if row['status'] != 'ready' or row['content_sha256'] != digest:
                raise unavailable()
            return public(row)
