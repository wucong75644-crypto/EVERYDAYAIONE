"""Recover only existing operations. Never infer acceptance from a timeout."""
import asyncio
from loguru import logger
from services.desktop_inference import Operation


class DesktopRecovery:
    def __init__(self, ledger, images, videos=None):
        self.videos = videos
        self.ledger = ledger
        self.images = images

    async def notification(self, provider_id):
        # The callback is only a hint. Never use its asserted price, user or result.
        found = await asyncio.to_thread(self.ledger.image_operation, provider_id)
        if not found:
            return False
        actor, row = found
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
            await asyncio.to_thread(self.ledger.defer, actor)
            unresolved.append(actor.request_id)
        if unresolved:
            logger.warning('Desktop orders pending reconciliation | request_ids={}', unresolved)
        return unresolved

    async def run(self):
        """Use the same authenticated task query after interruption; never resubmit."""
        while True:
            try:
                await self.sweep(300)
            except Exception as exc:
                logger.error('Desktop recovery unavailable | kind={}', type(exc).__name__)
            await asyncio.sleep(60)
