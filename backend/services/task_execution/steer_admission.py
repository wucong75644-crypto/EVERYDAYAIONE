"""One Actor request number covers either an addition or a control, never both."""
from contextlib import contextmanager
from hashlib import sha256

from psycopg.types.json import Jsonb

from services.websocket_manager import active_task_identity

ACCEPTED = frozenset({
    'requested', 'paused', 'already_paused', 'cancelled', 'already_cancelled',
    'resumed', 'already_pending', 'enqueued', 'already_enqueued',
})


class SteerConflict(Exception):
    """Rollback and look up the winning request before returning a result."""


def fingerprint(message):
    return sha256(message.strip().encode('utf-8')).hexdigest()


@contextmanager
def admission(db, candidate, user_id, org_id, request_id):
    """Only local SQL inside this transaction. Run classification before taking locks."""
    with db.transaction() as tx:
        if not active_task_identity(tx, user_id, org_id):
            raise SteerConflict
        cursor = tx._cursor
        cursor.execute("""SELECT id FROM conversations
            WHERE id=%s AND user_id=%s AND org_id IS NOT DISTINCT FROM %s::uuid
              AND scope_type='user' FOR UPDATE""", (candidate['conversation_id'], user_id, org_id))
        if not cursor.fetchone():
            raise SteerConflict
        cursor.execute("""SELECT id FROM tasks WHERE id=%s AND user_id=%s
            AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s
            AND type='chat' AND delivery_context @> '{"actor":true}'::jsonb
            AND turn_id IS NOT DISTINCT FROM %s::uuid AND execution_attempt=%s
            AND (status=%s OR (status='completed' AND request_params ? '_agent_task_root'))
            FOR UPDATE""", (candidate['id'], user_id, org_id, candidate['conversation_id'],
                            candidate['turn_id'], candidate['execution_attempt'], candidate['status']))
        if not cursor.fetchone():
            raise SteerConflict
        if request_id:
            cursor.execute("""SELECT id FROM conversation_control_events
                WHERE conversation_id=%s AND dedupe_key=%s LIMIT 1""",
                (candidate['conversation_id'], f'steer:{request_id}'))
            if cursor.fetchone():
                raise SteerConflict
        yield tx


def record_control(tx, candidate, request_id, message, action, result):
    """An applied command is a receipt of admission, not an execution snapshot."""
    if not request_id or result.get('outcome') not in ACCEPTED:
        return
    target = result['task_id']
    if str(target) != str(candidate['id']):
        raise SteerConflict
    payload = dict(message_sha256=fingerprint(message), outcome=result['outcome'],
                   task_id=str(target), execution_attempt=candidate['execution_attempt'])
    cursor = tx._cursor
    cursor.execute("""INSERT INTO conversation_control_events
        (conversation_id,task_id,turn_id,event_type,dedupe_key,payload,status,applied_at)
        VALUES (%s,%s,%s,%s,%s,%s,'applied',now())
        ON CONFLICT (task_id,dedupe_key) DO NOTHING RETURNING id""",
        (candidate['conversation_id'],candidate['id'],candidate['turn_id'],action,
         f'steer:{request_id}',Jsonb(payload)))
    if not cursor.fetchone():
        raise SteerConflict
