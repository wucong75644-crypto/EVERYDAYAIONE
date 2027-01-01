"""Recover only existing operations. Never infer acceptance from a timeout."""
import asyncio
from loguru import logger
from services.desktop_inference import Operation


class DesktopRecovery:
    def __init__(self, ledger, images, videos=None, *, workspace=None, enabled_orgs=(), catalog=None):
        self.videos = videos
        self.ledger = ledger
        self.images = images
        self.archive = None
        if workspace is not None and catalog is not None and ledger.archive_outputs and enabled_orgs:
            from services.desktop_output_archive import DesktopOutputArchive
            self.archive = DesktopOutputArchive(ledger, images, videos, workspace, enabled_orgs, catalog)

    async def notification(self, provider_id):
        # The callback is only a hint. Never use its asserted price, user or result.
        found = await asyncio.to_thread(self.ledger.image_operation, provider_id)
        if not found:
            return False
        actor, row = found
        if row.get('image_async'):
            # The authenticated callback woke the existing image lifecycle. Let
            # its durable claim serialize provider polling and release the slot.
            return True
        return await self.images.reconcile(Operation(self.ledger, actor), provider_id,
                                           row['model_id'], row['maximum'])

    async def sweep(self, seconds, limit=100):
        if seconds < 1:
            raise ValueError('Recovery requires a positive age')
        pending = await asyncio.to_thread(self.ledger.pending, seconds, limit)
        unresolved = []
        for actor, row in pending:
            try:
                if row['phase'] == 'reserved':
                    # The phase lock prevents a late dispatch from authorizing an external call.
                    if await asyncio.to_thread(self.ledger.release_unsubmitted, actor):
                        continue
                elif row.get('chat_due'):
                    if await asyncio.to_thread(self.ledger.expire_kie_hold, actor):
                        logger.warning('Desktop KIE hold expired | request_id={}', actor.request_id)
                        continue
                elif row.get('route') == '/api/v1/videos/generations':
                    if self.videos and row['provider_id']:
                        from services.desktop_video import reconcile_video
                        done, _ = await reconcile_video(self.videos, Operation(self.ledger, actor), row)
                        if done:
                            continue
                elif row['provider_id'] and await self.notification(row['provider_id']):
                    continue
            except Exception:
                logger.warning('Desktop recovery failed | request_id={}', actor.request_id)
            try:
                await asyncio.to_thread(self.ledger.defer, actor)
            except Exception:
                logger.warning('Desktop recovery defer failed | request_id={}', actor.request_id)
            unresolved.append(actor.request_id)
        if unresolved:
            logger.warning('Desktop orders pending reconciliation | request_ids={}', unresolved)
        return unresolved

    async def run(self):
        """Use the same authenticated task query after interruption; never resubmit."""
        async with asyncio.TaskGroup() as tasks:
            if self.archive is not None:
                tasks.create_task(self.archive.run())
            await self._run_orders()

    async def _run_orders(self):
        while True:
            try:
                await self.sweep(300)
            except Exception as exc:
                logger.error('Desktop recovery unavailable | kind={}', type(exc).__name__)
            await asyncio.sleep(60)
