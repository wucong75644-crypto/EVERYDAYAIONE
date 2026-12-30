"""Persist a private Web Actor's host ceiling independently of replaceable checkpoints."""
from dataclasses import replace

from psycopg.types.json import Jsonb

from core.database import get_db
from services.websocket_manager import active_task_identity
from .contracts import TaskError
from .reducer import digest
from .request_window import effective_limit
from .user_control import scope_database


PROTOCOL = 'host_action_protocol'
RECORD = '_host_action_v1'
_LEVELS = ('unbounded', 'read', 'partial_read', 'explain')


def _require(valid):
    if not valid:
        raise TaskError('REQUEST_CONTEXT_READ_UNCONFIRMED')


def _record(identity, first, ceiling):
    return dict(version=1, first=first, ceiling=ceiling,
                binding=digest([RECORD, *identity, first, ceiling]))


def _valid(value, identity):
    return (isinstance(value, dict) and type(value.get('version')) is int
            and value.get('first') in _LEVELS and value.get('ceiling') in _LEVELS
            and _LEVELS.index(value['ceiling']) >= _LEVELS.index(value['first'])
            and value == _record(identity, value['first'], value['ceiling']))


def _protocol(delivery):
    return type(delivery.get(PROTOCOL)) is int and delivery[PROTOCOL] == 1


def _inherited(cursor, delivery, identity):
    """364 copies delivery metadata. Verify the direct source before rebinding its ceiling."""
    actor, org, conversation, task, turn, message = identity
    source = delivery.get('source_owner_task_id')
    root = delivery.get('logical_task_id')
    if not source or source == task or not root:
        return False
    cursor.execute("""SELECT delivery_context FROM tasks WHERE id::text=%s AND user_id=%s
        AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s AND type='chat'
        AND turn_id=%s AND input_message_id=%s FOR SHARE""",
                   (source, actor, org, conversation, turn, message))
    row = cursor.fetchone()
    prior = row and row['delivery_context']
    return (isinstance(prior, dict) and prior.get('actor') is True and prior.get('channel') == 'web'
            and _protocol(prior) and prior.get('logical_task_id', source) == root
            and _valid(prior.get(RECORD), (actor, org, conversation, source, turn, message))
            and prior[RECORD] == delivery.get(RECORD))


def _resolve(cursor, delivery, identity, current, *, fresh):
    # A missing or damaged new binding cannot establish new authority. Keep the
    # non-dispatch path available for previously accepted work.
    if PROTOCOL not in delivery and RECORD not in delivery:
        if current is None:
            return None, None  # A legacy task without a host ceiling.
        if not fresh:
            return 'explain', None
    elif not _protocol(delivery):
        return 'explain', None
    saved = delivery.get(RECORD)
    if RECORD not in delivery:
        if not fresh or delivery.get('input_kind') == 'agent_task_continuation':
            return 'explain', None
        first = current or 'unbounded'
        ceiling = current
    else:
        if not _valid(saved, identity):
            if (delivery.get('input_kind') != 'agent_task_continuation'
                    or not _inherited(cursor, delivery, identity)):
                return 'explain', None
        first = saved['first']
        previous = None if saved['ceiling'] == 'unbounded' else saved['ceiling']
        ceiling = effective_limit(previous, current)
    record = _record(identity, first, ceiling or 'unbounded')
    return ceiling, record if record != saved else None


def bind_limit(*, claim, context, replay: bool):
    """Fence each claim in one transaction. Only initial binding and tightening write."""
    actor, org = context.actor_user_id, context.org_id
    _require(context.context_scope == 'user' and context.workspace_owner_id == actor
             and context.task_id == claim.task_id and context.conversation_id == claim.conversation_id
             and context.action_limit in (None, 'read', 'partial_read', 'explain'))
    identity = (actor, org, claim.conversation_id, claim.task_id, claim.turn_id, claim.input_message_id)
    with scope_database(get_db(), actor, org).transaction() as tx:
        _require(active_task_identity(tx, actor, org))
        cursor = tx._cursor
        cursor.execute("""SELECT id FROM conversations WHERE id=%s AND user_id=%s
            AND org_id IS NOT DISTINCT FROM %s::uuid AND scope_type='user'
            AND scope_id=user_id::text FOR SHARE""", (claim.conversation_id, actor, org))
        _require(cursor.fetchone())
        cursor.execute("""SELECT delivery_context FROM tasks WHERE user_id=%s
            AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s AND id=%s
            AND turn_id=%s AND input_message_id=%s AND type='chat' AND status='running'
            AND execution_token=%s AND execution_attempt=%s AND lease_expires_at>clock_timestamp()
            FOR UPDATE""", (*identity, claim.execution_token, claim.execution_attempt))
        row = cursor.fetchone()
        delivery = row and row['delivery_context']
        _require(isinstance(delivery, dict) and delivery.get('actor') is True and delivery.get('channel') == 'web')
        ceiling, save = _resolve(cursor, delivery, identity, context.action_limit,
                                 fresh=claim.execution_attempt == 1 and not replay)
        if save:
            cursor.execute("""UPDATE tasks SET delivery_context=delivery_context || %s
                WHERE id=%s AND status='running' AND execution_token=%s AND execution_attempt=%s
                AND lease_expires_at>clock_timestamp() RETURNING delivery_context""",
                           (Jsonb({PROTOCOL: 1, RECORD: save}), claim.task_id,
                            claim.execution_token, claim.execution_attempt))
            written = cursor.fetchone()
            _require(written and written['delivery_context'] == {**delivery, PROTOCOL: 1, RECORD: save})
        # The claim or its source may have required a lock wait. Check database
        # time again while holding those locks, including on the read-only path.
        cursor.execute("""SELECT 1 FROM tasks WHERE id=%s AND status='running'
            AND execution_token=%s AND execution_attempt=%s AND lease_expires_at>clock_timestamp()""",
                       (claim.task_id, claim.execution_token, claim.execution_attempt))
        _require(cursor.fetchone())
    return replace(context, action_limit=ceiling)
