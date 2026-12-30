"""Async, archive-only recovery for confirmed desktop media. No submission or billing."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from loguru import logger

from core.db_scope import DatabaseAccessKind as Kind, DatabaseScope, _scoped_cursor
from services.desktop_images import _trusted, low_memory
from services.desktop_inference import Principal
from services.desktop_workspace_media import MAX_VIDEO
from services.workspace_coordination import finish_file_io

_VIDEO = '/api/v1/videos/generations'
_ROUTES = (_VIDEO, '/api/v1/images/generations', '/api/v1/images/edits')
_WORKER = DatabaseScope(None, None, Kind.WORKER)
_MAX_ATTEMPTS = 36


def archive_available(pool):
    """Check deployment readiness without reading receipts or touching original billing."""
    try:
        with _scoped_cursor(pool, _WORKER) as cur:
            cur.execute("""SELECT count(*)=3 AS ready FROM information_schema.columns
                WHERE table_schema='public' AND table_name='desktop_inference'
                AND column_name IN ('archive_due_at','archive_attempts','archived_at')
                AND has_column_privilege('public.desktop_inference',column_name,'SELECT')
                AND has_column_privilege('public.desktop_inference',column_name,'UPDATE')""")
            return cur.fetchone()['ready']
    except Exception:
        return False


def schedule_archive(cur, actor, order):
    if order['route'] not in _ROUTES or not order['provider_id']:
        return
    # A savepoint preserves settlement if this optional migration has not been installed.
    try:
        with cur.connection.transaction():
            cur.execute("""UPDATE desktop_inference SET archive_due_at=now()
                WHERE id=%s AND user_id=%s AND org_id=%s AND phase='confirmed'
                AND archived_at IS NULL AND archive_due_at IS NULL""",
                        (actor.request_id, actor.user_id, actor.org_id))
    except Exception as exc:
        logger.error('Desktop archive not scheduled | request_id={} kind={}',
                     actor.request_id, type(exc).__name__)


def _claim(pool, orgs):
    # Persist a short lease before any network I/O. Attempts fence off late completions.
    with _scoped_cursor(pool, _WORKER) as cur:
        cur.execute("""WITH candidate AS (
              SELECT id FROM desktop_inference
              WHERE archive_due_at<=now() AND archived_at IS NULL AND phase='confirmed'
                AND provider_id IS NOT NULL AND org_id=ANY(%s::uuid[]) AND route=ANY(%s)
              ORDER BY archive_due_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            ) UPDATE desktop_inference d SET archive_due_at=now()+interval '5 minutes',
              archive_attempts=archive_attempts+1 FROM candidate c WHERE d.id=c.id
            RETURNING d.id,d.org_id,d.user_id,d.route,d.archive_attempts""",
                    (list(orgs), list(_ROUTES)))
        return cur.fetchone()


def _finish(pool, row, success):
    # No mutation to phase/usage/actual or updated_at, even after repeated delivery failures.
    exhausted = not success and row['archive_attempts'] >= _MAX_ATTEMPTS
    if exhausted:
        logger.error('Desktop archive requires review | request_id={}', row['id'])
    delay = min(43200, 30 * 2 ** min(11, row['archive_attempts'] - 1))
    with _scoped_cursor(pool, _WORKER) as cur:
        cur.execute("""UPDATE desktop_inference SET
              archive_due_at=CASE WHEN %s THEN NULL ELSE now()+make_interval(secs=>%s) END,
              archived_at=CASE WHEN %s THEN now() ELSE NULL END
            WHERE id=%s AND org_id=%s AND user_id=%s AND archive_attempts=%s
              AND phase='confirmed' AND archived_at IS NULL""",
                    (success or exhausted, delay, success, row['id'], row['org_id'], row['user_id'],
                     row['archive_attempts']))


async def _save_video(provider, order, path):
    receipt = await provider.query(order['provider_id'], order['model_id'])
    if receipt.state != 'success' or not receipt.url:
        raise ValueError('Original video unavailable')
    # Reuse the provider allowlist, never follow a redirect or log a signed URL.
    target = _trusted(receipt.url, provider.result_hosts)
    request = httpx.Request('GET', target, headers={'Accept-Encoding': 'identity'})
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            if (response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity'
                    or int(response.headers.get('content-length', 0)) > MAX_VIDEO):
                raise ValueError('Invalid original video')
            with path.open('xb') as output:
                async for chunk in response.aiter_raw(256 << 10):
                    if output.tell() + len(chunk) > MAX_VIDEO:
                        raise ValueError('Video too large')
                    await finish_file_io(output.write, chunk)
                if not output.tell():
                    raise ValueError('Empty original video')
        finally:
            await response.aclose()


class DesktopOutputArchive:
    """One low-memory consumer per desktop recovery process, independent of claim requests."""
    def __init__(self, ledger, images, videos, workspace, orgs, catalog):
        self.ledger, self.images, self.videos = ledger, images, videos
        self.workspace, self.orgs, self.catalog = workspace, orgs, catalog

    def _check_access(self, actor, order, video):
        if video:
            allowed = self.catalog.can_read_video(actor.org_id, actor.user_id, order['model_id'])
        else:
            allowed = self.catalog.image(actor.org_id, actor.user_id, order['alias'],
                                         order['route'].endswith('/edits')) == order['model_id']
        if allowed is not True:
            raise PermissionError('Model access revoked')

    async def _archive(self, row):
        actor = Principal(str(row['org_id']), str(row['user_id']), str(row['id']))
        video = row['route'] == _VIDEO
        kind = 'video' if video else 'image'
        # Scoped read checks current membership and ownership, even for a recovered lease.
        read = self.ledger.video_operation if video else self.ledger.image_result
        order = await asyncio.to_thread(read, actor, actor.request_id)
        if order['phase'] != 'confirmed' or not order['provider_id']:
            raise ValueError('Unconfirmed media')
        if await self.workspace.archived(actor, actor.request_id, kind):
            return
        await asyncio.to_thread(self._check_access, actor, order, video)
        with TemporaryDirectory(prefix='xl-output-') as directory:
            path = Path(directory) / ('source.mp4' if video else 'source')
            if video:
                await _save_video(self.videos, order, path)
            else:
                result = await self.images.retrieve(order['provider_id'], order['model_id'])
                await finish_file_io(path.write_bytes, result.content)
                del result
            await asyncio.to_thread(self._check_access, actor, order, video)
            saved = await self.workspace.archive(actor, actor.request_id, kind, path)
            if not saved or not saved.get('asset_id'):
                raise ValueError('Missing workspace receipt')

    async def step(self):
        if (not self.orgs or await asyncio.to_thread(low_memory)
                or not await asyncio.to_thread(self.workspace.available)):
            return False
        row = await asyncio.to_thread(_claim, self.ledger.pool, self.orgs)
        if not row:
            return False
        try:
            async with asyncio.timeout(180):
                await self._archive(row)
        except Exception as exc:
            logger.warning('Desktop archive pending | request_id={} attempt={} kind={}',
                           row['id'], row['archive_attempts'], type(exc).__name__)
            await asyncio.to_thread(_finish, self.ledger.pool, row, False)
        else:
            await asyncio.to_thread(_finish, self.ledger.pool, row, True)
        return True

    async def run(self):
        while True:
            try:
                if await asyncio.to_thread(archive_available, self.ledger.pool):
                    while await self.step():
                        await asyncio.sleep(0)
                    await asyncio.sleep(5)
                    continue
            except Exception as exc:
                logger.warning('Desktop archive unavailable | kind={}', type(exc).__name__)
            await asyncio.sleep(60)
