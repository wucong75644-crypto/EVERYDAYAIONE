"""Desktop receipts in the website image scheduler, with durable single-shot submission."""
import asyncio
from uuid import uuid4

from loguru import logger

from core.config import settings
from core.db_scope import DatabaseAccessKind, DatabaseScope, _scoped_cursor
from core.exceptions import TaskQueueFullError
from services.desktop_images import low_memory
from services.desktop_workspace_inputs import sign_edit
from services.desktop_inference import InferenceError, Operation, Principal


class _QueuedImage(Operation):
    """Recheck the original employee, grant and durable claim immediately before send."""

    def __init__(self, queue, actor, row):
        super().__init__(queue.ledger, actor)
        self.catalog = queue.catalog
        self.workspace = queue.workspace
        self.row = row
        self.dispatched = False

    async def check_model(self):
        row, actor = self.row, self.actor
        model = await asyncio.to_thread(self.catalog.image, actor.org_id, actor.user_id,
                                        row['alias'], row['route'].endswith('/edits'))
        if model != row['model_id']:
            raise InferenceError(403, 'model_forbidden', '图片模型已变更')

    async def renew(self):
        status = await asyncio.to_thread(self.ledger.renew_image_claim, self.actor, self.row['image_claim'])
        if status == 'lost':
            raise InferenceError(409, 'image_claim_lost', '图片执行权已变更')
        if status == 'timeout':
            raise InferenceError(409, 'image_queue_timeout', '图片等待超时')
        if status != 'ok':
            raise InferenceError(409, 'image_claim_expired', '图片执行权已过期')

    async def dispatch(self):
        await self.check_model()
        for asset_id in dict.fromkeys(self.row['image_input'].get('image_asset_ids', ())):
            await self.workspace.check(self.actor, asset_id, 'image')
        if self.row['image_input'].get('image_asset_ids'):
            await self.renew()
        await asyncio.to_thread(self.ledger.dispatch, self.actor, claim=self.row['image_claim'])
        self.dispatched = True

    async def failed(self):
        if self.dispatched:
            await super().failed()
        else:
            await asyncio.to_thread(self.ledger.release_unsubmitted, self.actor,
                                    claim=self.row['image_claim'])


class DesktopImageQueue:
    def __init__(self, ledger, catalog, images, limiter=None, *, workspace=None):
        self.workspace = workspace
        self.ledger = ledger
        self.catalog = catalog
        self.images = images
        self.limiter = limiter

    def _due(self, limit):
        # No prompts, images or presigned URLs in the discovery page or job closures.
        with _scoped_cursor(self.ledger.pool, DatabaseScope(None, None, DatabaseAccessKind.WORKER)) as cur:
            cur.execute("""SELECT org_id,user_id,id FROM desktop_inference
                        WHERE image_async AND image_due <= now()
                        ORDER BY image_due,created_at,id LIMIT %s""", (limit,))
            return [Principal(str(r['org_id']), str(r['user_id']), str(r['id'])) for r in cur.fetchall()]

    async def candidates(self, limit=20):
        rows = await asyncio.to_thread(self._due, limit)
        return [(a.request_id, (a.org_id, a.user_id), 'desktop',
                 lambda actor=a: self.advance(actor)) for a in rows]

    async def tick(self):
        """One awaited page for isolated verification. Production uses ChatImageLifecycle.scan."""
        for _, _, _, run in await self.candidates():
            await run()

    def _claim(self, actor):
        # A worker can die before or after Redis acquisition. The next owner uses
        # the same slot ID. Only the current claim may cross the SQL send marker.
        with self.ledger._cursor(actor) as cur:
            cur.execute("""UPDATE desktop_inference SET image_claim=%s,
                        image_due=clock_timestamp()+make_interval(secs=>%s)
                        WHERE id=%s AND org_id=%s AND user_id=%s AND image_async AND image_due<=now()
                        RETURNING phase,actual,alias,route,model_id,maximum,image_input,image_claim,
                        provider_id,created_at < now()-make_interval(secs=>%s) AS expired""",
                        (uuid4(), settings.chat_image_submission_lease_seconds, actor.request_id,
                         actor.org_id, actor.user_id, settings.chat_image_queue_timeout_seconds))
            row = cur.fetchone()
            if row and row['phase'] == 'reserved':
                # A Redis restart may drop slots of already submitted jobs. A
                # queued job cannot jump ahead until their polls restore them.
                cur.execute("""SELECT id FROM desktop_inference WHERE image_async AND actual IS NULL
                            AND org_id=%s AND user_id=%s AND phase <> 'reserved' LIMIT %s""",
                            (actor.org_id, actor.user_id, settings.rate_limit_global_tasks + 1))
                row['active'] = tuple(str(r['id']) for r in cur.fetchall())
            return row

    def _reschedule(self, actor, claim):
        with self.ledger._cursor(actor) as cur:
            # With a callback configured, only poll periodically for missed events.
            # Unsubmitted work retains the normal website queue cadence.
            delay = 15 if self.images.callback_url else 0
            cur.execute("""UPDATE desktop_inference SET image_claim=NULL,
                        image_due=clock_timestamp()+make_interval(secs=>CASE WHEN provider_id IS NULL
                            THEN 0 ELSE %s END)
                        WHERE id=%s AND org_id=%s AND user_id=%s AND image_claim=%s AND actual IS NULL""",
                        (delay, actor.request_id, actor.org_id, actor.user_id, claim))
            if cur.rowcount:
                return False
            cur.execute("""SELECT actual FROM desktop_inference
                        WHERE id=%s AND org_id=%s AND user_id=%s""",
                        (actor.request_id, actor.org_id, actor.user_id))
            return cur.fetchone()['actual'] is not None

    def _retire(self, actor):
        with self.ledger._cursor(actor) as cur:
            cur.execute("""UPDATE desktop_inference SET image_due=NULL,image_claim=NULL
                        WHERE id=%s AND org_id=%s AND user_id=%s AND image_async AND actual IS NOT NULL""",
                        (actor.request_id, actor.org_id, actor.user_id))

    def _hold_for_release(self, actor, claim):
        # Renew only our own unsubmitted lease. A stale signer must not drop
        # another worker's slot if its claim has already been taken over.
        with self.ledger._cursor(actor) as cur:
            cur.execute('''UPDATE desktop_inference SET
                        image_due=clock_timestamp()+make_interval(secs=>%s)
                        WHERE id=%s AND org_id=%s AND user_id=%s AND image_claim=%s
                        AND phase='reserved' AND image_async''',
                        (settings.chat_image_submission_lease_seconds, actor.request_id,
                         actor.org_id, actor.user_id, claim))
            return cur.rowcount == 1

    async def _advance(self, actor, row, limiter):
        if row['actual'] is not None:
            return
        if row['phase'] == 'reserved' and row['expired']:
            await asyncio.to_thread(self.ledger.release_unsubmitted, actor, claim=row['image_claim'])
            return
        # Do not hold a submission thread or a processing semaphore between polls.
        # Re-register active work after a Redis restart. Reconciliation must still
        # proceed if Redis is full or temporarily unavailable.
        if row['phase'] != 'reserved':
            if limiter:
                try:
                    await limiter.acquire_image_slot(actor.user_id, 'desktop', actor.request_id, actor.org_id)
                except Exception:
                    logger.warning('Desktop image slot renewal pending | request_id={}', actor.request_id)
            if row['provider_id']:
                await self.images.reconcile(Operation(self.ledger, actor), row['provider_id'],
                                            row['model_id'], row['maximum'])
            # Without a receipt, DesktopRecovery alerts for manual reconciliation.
            # An expired lease is not permission to resubmit or refund.
            return
        if not limiter or await asyncio.to_thread(low_memory):
            return
        try:
            await limiter.acquire_image_slot(actor.user_id, 'desktop', actor.request_id, actor.org_id,
                                              required_slots=row['active'])
        except TaskQueueFullError:
            return
        op = _QueuedImage(self, actor, row)
        try:
            payload = row['image_input']
            ids = payload.get('image_asset_ids')
            urls = []
            if ids:
                await op.check_model()
                hashes = payload.get('asset_sha256')
                if (not isinstance(hashes, list) or len(hashes) != len(ids)
                        or any(not isinstance(h, str) or len(h) != 64 for h in hashes)):
                    raise InferenceError(409, 'asset_changed', '素材校验信息缺失')
                try:
                    if self.workspace is None:
                        raise InferenceError(503, 'workspace_unavailable', '工作区暂不可用')
                    urls = await sign_edit(self.workspace, actor, ids, expected=hashes, renew=op.renew)
                except InferenceError:
                    raise
                except Exception:
                    raise InferenceError(503, 'workspace_unavailable', '素材签读暂不可用') from None
            await self.images.submit_queued(op, row['model_id'], payload, row['maximum'],
                                            workspace_urls=urls)
        except Exception as exc:
            if isinstance(exc, InferenceError) and not op.dispatched:
                if exc.code == 'image_claim_lost':
                    return
                if exc.code == 'image_claim_expired' or exc.code in ('workspace_unavailable', 'media_capacity'):
                    # Storage pressure and expired signer leases are retryable
                    # only while this worker still owns the unsubmitted order.
                    if await asyncio.to_thread(self._hold_for_release, actor, row['image_claim']):
                        await limiter.release(actor.user_id, 'desktop', actor.org_id,
                                              actor.request_id, strict=True)
                    return
            # A DB acknowledgement can be lost. Only a still-reserved row with
            # this exact claim can be released as unsubmitted.
            await asyncio.to_thread(self.ledger.release_unsubmitted, actor, claim=row['image_claim'])
            raise

    async def advance(self, actor):
        from api.deps import get_task_limit_service
        row = await asyncio.to_thread(self._claim, actor)
        if not row:
            return
        limiter = self.limiter or await get_task_limit_service()
        try:
            await self._advance(actor, row, limiter)
        except Exception as exc:
            logger.warning('Desktop image work pending | request_id={} type={}',
                           actor.request_id, type(exc).__name__)
        finally:
            # Terminal rows remain discoverable until Redis acknowledged cleanup.
            if await asyncio.to_thread(self._reschedule, actor, row['image_claim']) and limiter:
                await limiter.release(actor.user_id, 'desktop', actor.org_id, actor.request_id, strict=True)
                if row['route'].endswith('/edits') and self.images.storage:
                    await self.images.storage.cleanup_recovered(actor.request_id)
                await asyncio.to_thread(self._retire, actor)
