"""Durable authenticated steer delivery; recording is not requirement approval."""
import hashlib
from typing import Literal
from uuid import UUID
from pydantic import Field, model_serializer, model_validator
from .contracts import Fact, TaskError
from .steer_attachments import Attachment


class UserChange(Fact):
    event_id: UUID
    owner_task_id: UUID
    message: str = Field(min_length=1, max_length=20000)
    message_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    delivered: bool = False
    attachments: tuple[Attachment, ...] = Field(default=(), max_length=16)

    @model_serializer(mode='wrap')
    def omit_empty_attachments(self, handler):
        result = handler(self)
        if not self.attachments:
            result.pop('attachments', None)
        return result

    @model_validator(mode='after')
    def original_text(self):
        if not self.message.strip() or hashlib.sha256(self.message.encode()).hexdigest() != self.message_sha256:
            raise TaskError('TASK_USER_CHANGE_SOURCE_INVALID')
        return self


class UserChanges(Fact):
    version: Literal[1] = 1
    root_task_id: UUID
    items: tuple[UserChange, ...] = Field(default=(), max_length=32)

    @model_validator(mode='after')
    def bounded(self):
        if len({i.event_id for i in self.items}) != len(self.items) or sum(len(i.message.encode()) for i in self.items) > 256000:
            raise TaskError('TASK_USER_CHANGE_INBOX_INVALID')
        return self


def restore(payload, *, root_task_id, owner_task_id, inherited_root_task_id=None):
    raw = (payload or {}).get('_task_user_changes')
    if raw is None:
        return None
    value = UserChanges.model_validate(raw)
    if str(value.root_task_id) != str(root_task_id) or any(
        not i.delivered and str(i.owner_task_id) != str(owner_task_id)
        and str(inherited_root_task_id) != str(root_task_id) for i in value.items
    ):
        raise TaskError('TASK_USER_CHANGE_REPLAY_SCOPE_MISMATCH')
    if (payload.get('_request_context_v1') or {}).get('catalog_version') == 2:
        seen = payload.get('_task_direct_seen', [])
        delivered = {str(item.event_id) for item in value.items if item.delivered}
        if (not isinstance(seen, list) or any(not isinstance(key, str) or key not in delivered for key in seen)
                or len(set(seen)) != len(seen)):
            raise TaskError('TASK_DIRECT_INPUT_CURSOR_INVALID')
        pending = set()
        for item in value.items:
            if not item.delivered:
                pending.add(item.owner_task_id)
            elif item.owner_task_id in pending:
                raise TaskError('TASK_USER_CHANGE_REPLAY_SCOPE_MISMATCH')
    return value


def merge(previous, captured, *, root_task_id):
    value = UserChanges.model_validate(captured)
    if str(value.root_task_id) != str(root_task_id):
        raise TaskError('TASK_USER_CHANGE_CAPTURE_SCOPE_MISMATCH')
    if previous is None:
        return value
    old = {i.event_id: i for i in previous.items}
    if (previous.root_task_id != value.root_task_id
            or tuple(old) != tuple(i.event_id for i in value.items[:len(old)])):
        raise TaskError('TASK_USER_CHANGE_CAPTURE_SOURCE_CHANGED')
    items = []
    for item in value.items:
        prior = old.get(item.event_id)
        if prior is not None:
            if prior.model_dump(exclude={'delivered'}) != item.model_dump(exclude={'delivered'}):
                raise TaskError('TASK_USER_CHANGE_CAPTURE_SOURCE_CHANGED')
            item = item.model_copy(update={'delivered': prior.delivered or item.delivered})
        items.append(item)
    return value.model_copy(update={'items': tuple(items)})


class WithdrawnSteer(Exception):
    """A previously read command was withdrawn before the atomic capture."""


async def capture(db, *, actor_user_id, org_id, task_id, execution_token, event_id):
    from core.db_scope import AsyncScopedDatabaseClient, DatabaseScope, DatabaseAccessKind, database_scope_from_client
    from core.local_db import AsyncLocalDBClient
    expected = DatabaseScope(str(actor_user_id), str(org_id) if org_id else None, DatabaseAccessKind.RUNTIME)
    current = database_scope_from_client(db)
    if current is not None and current != expected:
        # Request IDs are metadata; authority must match exactly.
        if (current.actor_user_id, current.org_id, current.access_kind) != (expected.actor_user_id, expected.org_id, expected.access_kind):
            raise TaskError('TASK_USER_CHANGE_DATABASE_SCOPE_MISMATCH')
    if current is None and isinstance(db, AsyncLocalDBClient):
        db = AsyncScopedDatabaseClient(db, expected)
    from psycopg.errors import InsufficientPrivilege
    try:
        response = await db.rpc('capture_agent_task_user_change', {
            'p_task_id': str(task_id), 'p_execution_token': str(execution_token), 'p_event_id': str(event_id),
        }).execute()
    except InsufficientPrivilege as error:
        # Capture already validated the claimant and lease before checking
        # the locked source. Only suppress that exact conflict, and only
        # after verifying the immutable withdrawal on this same event.
        if error.diag.message_primary != 'TASK_USER_CHANGE_SOURCE_INVALID':
            raise
        check = await (db.table('conversation_control_events').select('applied_at,applied_execution_token')
                       .eq('task_id', str(task_id)).eq('id', str(event_id))
                       .eq('event_type', 'steer').eq('status', 'ignored').maybe_single().execute())
        row = check.data if check else None
        if row and row.get('applied_at') and row.get('applied_execution_token') is None:
            raise WithdrawnSteer from None
        raise
    result = response.data if response else None
    if not isinstance(result, dict) or result.get('outcome') != 'captured':
        raise TaskError('TASK_USER_CHANGE_CAPTURE_UNCONFIRMED')
    return result['inbox']


def followup_event(checkpoint, changes, owner):
    # The adoption RPC appends one directive after the captured prefix.
    # The continuation receipt ID belongs to another ledger, not this inbox.
    turn = checkpoint.get('_task_followup') or {}
    original = checkpoint.get('_task_followup_input_checkpoint') or {}
    if not turn or '_task_followup_input_checkpoint' not in checkpoint:
        return None
    previous = (original.get('_task_user_changes') or {}).get('items', ())
    prior_ids = {row['event_id'] for row in previous}
    first = next((i for i in changes if str(i.owner_task_id) == str(owner)
                  and str(i.event_id) not in prior_ids), None)
    if not first or getattr(first, 'attachments', ()) or first.message_sha256 != turn.get('input_sha256'):
        return None
    snapshot = original.get('_request_context_v1') or {}
    if snapshot.get('catalog_version') == 2:
        current = checkpoint.get('_request_context_v1') or {}
        source = turn.get('input_message_id')
        if (not source or source != snapshot.get('input_message_id') or source != current.get('input_message_id')
                or snapshot.get('context_revision') != current.get('context_revision')
                or not any(row.get('message_id') == source and row.get('task_id') == str(owner)
                           for row in snapshot.get('requests', ()))):
            return None
    return first.event_id


def turn_events(runtime, *, include_receipt=True):
    """Prefer actual user updates over the receipt for their preceding turn."""
    items = [i for i in getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
             if str(i.owner_task_id) == str(runtime.task_id)]
    if not items:
        return []
    receipt = followup_event(getattr(runtime, 'checkpoint_base', {}), items, runtime.task_id)
    updates = [i for i in items if i.event_id != receipt]
    return updates or (items if include_receipt else [])


def has_unprocessed_input(runtime):
    if not getattr(runtime, 'chat_input_facts', None):
        return False
    seen = runtime.task_direct_seen
    return bool(runtime._steer_messages) or any(
        not item.delivered or str(item.event_id) not in seen
        for item in turn_events(runtime, include_receipt=False))


def activate_for_delivery(state, changes, *, unreviewed=False):
    """Do not skip undelivered input when old output has just completed.

    This opens the existing model window; it does not change any requirement,
    increase a budget or authorize another operation version.
    """
    if (state is not None and state.status == 'completed' and (unreviewed or (changes is not None
        and changes.root_task_id == state.root_task_id and any(not i.delivered for i in changes.items)))):
        from .contracts import TaskState
        return TaskState.model_validate({**state.model_dump(), 'revision': state.revision + 1, 'status': 'active'})
    return state
