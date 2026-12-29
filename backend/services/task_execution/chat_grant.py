"""One paid selection from an authenticated chat send, never from model text."""
from __future__ import annotations

import hashlib
import time
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import TaskError
from .reducer import digest

# Upper bounds follow the existing single-batch and chat credit ceilings.
class ImageGrant(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source_message_id: str = Field(pattern=r'^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$')
    max_images: int = Field(ge=1, le=15)
    max_credits: int = Field(ge=1, le=300)
    items: list[Annotated[int, Field(ge=1, le=100)]] = Field(max_length=15)

    @model_validator(mode='after')
    def selected(self):
        if self.items and (len(set(self.items)) != len(self.items) or len(self.items) != self.max_images):
            raise ValueError('IMAGE_GRANT_INVALID_SELECTION')
        return self


def _target(state):
    from . import content_objects as content
    drafts = [(row, [i['item_index'] for i in row['items'] if i.get('awaiting_confirmation') and not i.get('image_status')])
              for row in content.catalog(state, for_model=True)
              if row.get('confirmation_tool') == 'generate_image']
    available = [(row, indices) for row, indices in drafts if indices]
    if len(available) != 1:
        raise ValueError('IMAGE_GRANT_TARGET_CHANGED')
    row, indices = available[0]
    artifact, record, _ = content._load_record(state, {
        'artifact_id': row['artifact_id'], 'item_index': indices[0]})
    compiled = {}
    for index in indices:
        args, _ = content.compile_input(state, 'generate_image', {}, dict(
            artifact_id=artifact.id, item_index=index, sha256=artifact.sha256))
        compiled[str(index)] = digest({k:v for k,v in args.items() if k != 'source_prompt'})
    return dict(root=str(state.root_task_id), compiled=compiled, artifact_id=artifact.id, object_key=record.object_key, revision=record.revision,
                sha256=artifact.sha256, pending=indices)


def snapshot(cur, grant, *, user_id, org_id, conversation_id):
    """Freeze the uniquely identified draft (including its source images) before model execution."""
    from .contracts import TaskState
    cur.execute("""SELECT s.state FROM agent_task_states s JOIN tasks t ON t.id=s.owner_task_id
        JOIN messages m ON m.id=t.assistant_message_id AND m.conversation_id=s.conversation_id
        WHERE s.actor_user_id=%s AND s.org_id IS NOT DISTINCT FROM %s::uuid
        AND s.conversation_id=%s AND t.conversation_id=s.conversation_id
        AND t.user_id=s.actor_user_id AND t.org_id IS NOT DISTINCT FROM s.org_id
        AND t.type='chat' AND m.role='assistant' AND m.id=%s
        AND t.status='completed' AND m.status='completed'
        AND NOT EXISTS (SELECT 1 FROM messages newer WHERE newer.conversation_id=m.conversation_id
              AND newer.role='assistant' AND newer.created_at>m.created_at)
        LIMIT 2""", (user_id, org_id, conversation_id, grant.source_message_id))
    rows = cur.fetchall()
    if len(rows) != 1:
        raise ValueError('IMAGE_GRANT_TARGET_CHANGED')
    try:
        target = _target(TaskState.model_validate(rows[0]['state']))
    except (TaskError, ValueError) as exc:
        raise ValueError('IMAGE_GRANT_TARGET_CHANGED') from exc
    if not set(grant.items).issubset(target['pending']):
        raise ValueError('IMAGE_GRANT_TARGET_CHANGED')
    return target


def guard_unbound(owner, parent, call_id):
    from .user_changes import turn_events
    delivery = parent.get('delivery_context') or {}
    if not delivery.get('image_grant'):
        return
    operations = getattr(owner, '_task_image_operations', None)
    events = turn_events(getattr(operations, 'runtime', None), include_receipt=False)
    if events:
        return
    grant = getattr(operations, 'chat_grant', None)
    if (not grant or call_id not in (getattr(operations, 'batch_approval', None) or {})):
        from services.handlers.chat_image_request import ChatImageNotAcceptedError
        raise ChatImageNotAcceptedError('IMAGE_GRANT_OUT_OF_SCOPE', '本次授权只适用于指定稿件，未提交。')


def envelope(grant, *, task_id, message, target, input_message_id=None):
    if not isinstance(message, str) or not message.strip() or not task_id:
        raise ValueError('IMAGE_GRANT_INVALID_SOURCE')
    return dict(target=target, scope=ImageGrant.model_validate(grant).model_dump(mode='json'),
                task_id=str(task_id), message_sha256=hashlib.sha256(message.strip().encode()).hexdigest(),
                input_message_id=str(input_message_id) if input_message_id else None,
                expires=time.time() + 300)


def selection_hint(runtime, request):
    """Show only the current selection, never a credential or a model-supplied instruction."""
    from .user_changes import turn_events
    raw = getattr(runtime, 'image_selection', None)
    if not isinstance(raw, dict) or turn_events(runtime, include_receipt=False):
        return ''
    if (raw.get('task_id') != str(runtime.task_id) or time.time() >= raw['expires']
            or not raw.get('input_message_id') or raw['input_message_id'] != str(request.context_anchor.input_message_id)):
        return ''
    grant = ImageGrant.model_validate(raw['scope'])
    choice = ('仅第' + '、'.join(map(str, grant.items)) + '稿，各一张' if grant.items
              else '委托你按本条要求选稿，每稿一张')
    return (f" 本条用户授权第{int(raw['target']['revision'])}版，{choice}，"
            f"最多{grant.max_images}张，总计不超过{grant.max_credits}积分。"
            "按原稿及原参考图提议，若与正文冲突先澄清。")


def _source(delivery, event_id, original):
    if original:
        return delivery.get('image_grant')
    return None


def _validate(raw, *, task_id, input_id, event):
    grant = ImageGrant.model_validate(raw['scope'])
    if (not time.time() < raw['expires'] <= time.time() + 300
            or str(task_id) != raw['task_id'] or raw['input_message_id'] != input_id
            or not event.delivered or event.attachments
            or str(event.owner_task_id) != str(task_id)
            or raw['message_sha256'] != hashlib.sha256(event.message.strip().encode()).hexdigest()):
        raise TaskError('IMAGE_GRANT_STALE')
    return grant


def read(handler, request, runtime, proof, quotes, binding):
    """Absence falls back to an interactive review, mismatched grants never do."""
    from .user_changes import followup_event, turn_events
    from .user_control import scope_database
    if getattr(handler, '_actor_enabled', False) is not True or not hasattr(handler, 'db'):
        return None
    events = turn_events(runtime)
    event = events[-1]
    eid = str(event.event_id)
    original = event.event_id == followup_event(runtime.checkpoint_base, events, runtime.task_id)
    input_id = str(runtime.checkpoint_base['_task_followup']['input_message_id']) if original else None
    db = scope_database(handler.db, request.user_id, handler.org_id)
    with db.transaction() as tx:
        cur = tx._cursor
        cur.execute("""SELECT t.delivery_context, t.input_message_id FROM tasks t
            JOIN conversations c ON c.id=t.conversation_id AND c.user_id=t.user_id
                AND c.org_id IS NOT DISTINCT FROM t.org_id
            WHERE t.id=%s AND t.conversation_id=%s AND t.user_id=%s
            AND t.org_id IS NOT DISTINCT FROM %s::uuid AND t.type='chat'
            AND t.execution_token=%s AND t.status='running' AND c.scope_type='user'""",
            (runtime.task_id, request.conversation_id, request.user_id, handler.org_id,
             handler._actor_execution_token))
        row = cur.fetchone()
    if not row:
        raise TaskError('IMAGE_GRANT_STALE')
    delivery = row['delivery_context'] or {}
    raw = _source(delivery, eid, original)
    if raw is None:
        return None
    if (delivery.get('channel') != 'web' or delivery.get('actor') is not True
            or getattr(request, 'permission_mode', None) not in ('auto','ask')
            or (original and input_id != str(row['input_message_id']))
            or proof['event_id'] != eid or 'proposed_items' not in proof):
        raise TaskError('IMAGE_GRANT_TARGET_CHANGED')
    grant = _validate(raw, task_id=runtime.task_id, input_id=input_id, event=event)
    try:
        current = _target(runtime.task_execution_state)
    except (ValueError, TaskError) as exc:
        raise TaskError('IMAGE_GRANT_TARGET_CHANGED') from exc
    if (current != raw.get('target')
            or any(proof[k] != current[k] for k in ('artifact_id', 'revision', 'object_key'))
            or not set(proof['proposed_items']).issubset(current['pending'])):
        raise TaskError('IMAGE_GRANT_TARGET_CHANGED')
    items = proof['proposed_items']
    for key in quotes:
        slot = runtime.checkpoint_base['_media_decisions_v1']['bindings'][key]
        if current['compiled'][str(slot['item_index'])] != slot.get('compiled_arguments_sha256'):
            raise TaskError('IMAGE_GRANT_TARGET_CHANGED')
    cost = sum(q['settings']['estimated_credits'] for q in quotes.values())
    if (not items or len(items) != len(quotes) or len(items) > grant.max_images
            or (grant.items and sorted(grant.items) != sorted(items)) or cost > grant.max_credits):
        raise TaskError('IMAGE_GRANT_OUT_OF_SCOPE')
    if eid in (delivery.get('image_grant_uses') or {}):
        raise TaskError('IMAGE_GRANT_USED')
    return dict(event_id=eid, original=original, input_id=input_id,
                source=digest(raw), binding=binding, expires=raw['expires'])


def claim(cur, owner, grant):
    """Called under the parent lock in the same transaction as child admission."""
    from psycopg.types.json import Jsonb
    cur.execute('SELECT delivery_context, input_message_id FROM tasks WHERE id=%s FOR UPDATE',
                (owner.task_id,))
    row = cur.fetchone()
    if not row:
        raise TaskError('IMAGE_GRANT_STALE')
    delivery = row['delivery_context'] or {}
    eid = grant['event_id']
    raw = _source(delivery, eid, grant['original'])
    if (delivery.get('channel') != 'web' or delivery.get('actor') is not True
            or digest(raw) != grant['source'] or time.time() >= grant['expires']
            or (grant['original'] and grant['input_id'] != str(row['input_message_id']))):
        raise TaskError('IMAGE_GRANT_STALE')
    uses = dict(delivery.get('image_grant_uses') or {})
    if eid in uses:
        if uses[eid] != grant['binding']:
            raise TaskError('IMAGE_GRANT_USED')
        return
    uses[eid] = grant['binding']
    cur.execute("""UPDATE tasks SET delivery_context=jsonb_set(delivery_context,
        '{image_grant_uses}', %s, true) WHERE id=%s RETURNING id""", (Jsonb(uses),owner.task_id))
    if not cur.fetchone():
        raise TaskError('IMAGE_GRANT_STALE')
