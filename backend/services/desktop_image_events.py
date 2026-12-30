"""The durable order is the snapshot. Pub/Sub only carries an invalidation."""
import json
from datetime import timezone
from uuid import UUID

from loguru import logger

from services.websocket_redis import WS_CHANNEL


def publish_image(redis, actor):
    """Call after commit. A missed wakeup never changes the charge or permits replay."""
    if redis is None:
        return
    try:
        # No source filter: the committing worker can own an interested socket too.
        redis.publish(WS_CHANNEL, json.dumps({
            'target_type': 'desktop_image',
            'target_id': str(actor.user_id),
            'org_id': str(actor.org_id),
            'message': {'request_id': str(actor.request_id)},
        }))
    except Exception as exc:
        logger.warning('Desktop notification pending refresh | request_id={} error_type={}',
                       actor.request_id, type(exc).__name__)


def image_statuses(cur, actor, request_ids):
    if not 1 <= len(request_ids) <= 50:
        raise ValueError('Expected 1 to 50 image IDs')
    unique = list(dict.fromkeys(UUID(str(rid)) for rid in request_ids))
    cur.execute("""SELECT id,phase,actual,updated_at,provider_id IS NOT NULL AS received
                FROM desktop_inference
                WHERE org_id=%s AND user_id=%s AND image_async AND id=ANY(%s::uuid[])""",
                (actor.org_id, actor.user_id, unique))
    by_id = {row['id']: row for row in cur.fetchall()}
    return [_snapshot(by_id[rid]) for rid in unique if rid in by_id]


def recover_images(cur, actor):
    cur.execute("""SELECT id,phase,actual,updated_at,provider_id IS NOT NULL AS received
                FROM desktop_inference WHERE org_id=%s AND user_id=%s AND image_async
                AND (actual IS NULL OR (phase='confirmed' AND image_delivered_at IS NULL))
                ORDER BY created_at DESC,id DESC LIMIT 50""", (actor.org_id, actor.user_id))
    return [_snapshot(row) for row in cur.fetchall()]


def _snapshot(row):
    # Only queued -> running -> terminal or queued -> terminal can occur.
    # Poll timestamps, retries and private ledger changes never invent new events.
    phase = row['phase']
    if row['actual'] is None:
        phase = 'queued' if phase == 'reserved' else 'running'
    return dict(
        request_id=str(row['id']), phase=phase, actual=row['actual'],
        result_ready=phase == 'confirmed' and row['received'],
        sequence={'queued': 1, 'running': 2, 'confirmed': 3, 'refunded': 3}[phase],
        updated_at=row['updated_at'].astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
    )
