"""Approve a saved selection once, after native preparation, before any paid IO."""
import asyncio
from copy import deepcopy
import json
import time

from .contracts import TaskError
from .reducer import digest
from .request_window import input_guard


def _label(reference):
    # A content index alone is not unique across turns. Never show filesystem paths.
    position = reference.get('content_index')
    source = reference.get('message_id') or reference.get('source_message_id')
    name = f"消息 …{str(source)[-8:]}" if source else "素材"
    if isinstance(position, int):
        name += f" 第{position + 1}项"
    return f"{name} · 图 {digest(reference)[:12]}"


def _preview(runtime, calls, operations, keys):
    from services.handlers.chat_image_request import validate_single_image_request
    from core.config import get_settings
    from .user_changes import turn_events

    ledger = runtime.checkpoint_base['_media_decisions_v1']
    events = turn_events(runtime)
    if not events or not events[-1].delivered or not operations:
        raise TaskError('IMAGE_BATCH_CONTEXT_CHANGED')
    event = events[-1]
    proof = next((p for p in ledger['items'] if p['event_id'] == str(event.event_id)), None)
    if (not proof or proof['owner_task_id'] != str(runtime.task_id)
            or proof['message_sha256'] != event.message_sha256 or proof['tool'] != 'generate_image'):
        raise TaskError('IMAGE_BATCH_INPUT_CHANGED')
    selected = proof.get('proposed_items', proof.get('approved_items'))
    artifacts = {a.id: a for a in runtime.task_execution_state.artifacts}
    rows, quotes = {}, {}
    total = 0
    for call in calls:
        key = call['id']
        if key not in keys:
            if call['name'] == 'generate_image':
                raise TaskError('IMAGE_BATCH_MIXED')
            continue
        slot = ledger['bindings'][key]
        index = slot['item_index']
        if (index in rows or call['name'] != 'generate_image' or
                any(slot[k] != proof[k] for k in ('tool','revision','artifact_id','object_key'))):
            raise TaskError('IMAGE_BATCH_SELECTION_CHANGED')
        binding = operations.bindings[key]
        recipe = json.loads(artifacts[binding.planning_artifact_id].inline_text)
        if recipe['arguments_sha256'] != binding.arguments_sha256:
            raise TaskError('IMAGE_BATCH_RECIPE_CHANGED')
        refs = recipe['resolved']
        settings = validate_single_image_request(recipe['normalized'], len(refs))
        quotes[key] = dict(settings=settings, references=refs, arguments=binding.arguments_sha256)
        cost = settings['estimated_credits']
        total += cost
        labels = [_label(r) for r in refs]
        reference = '、'.join(labels) or '无'
        rows[index] = (f"{settings['model']} · {cost} 积分 · 参考图 {reference}\n"
                       + settings['prompt'])
    limits = get_settings()
    if (not rows or sorted(rows) != selected or set(quotes) != keys
            or len(rows) > limits.chat_image_max_requests or total > limits.chat_image_max_credits):
        raise TaskError('IMAGE_BATCH_INCOMPLETE_OR_OVER_BUDGET')
    title = (f"第 {proof['revision']} 版 · 方案 {', '.join(map(str, sorted(rows)))}"
             f"\n共 {len(rows)} 张，预计 {total} 积分。请核对每项，选错请拒绝后重新指定。")
    display = {f'方案 {i}': rows[i] for i in sorted(rows)}
    return proof, quotes, title, display


async def request_confirmation(handler, request, binding, title, display, timeout):
    from services.handlers.chat_tool_mixin import ChatToolMixin, ws_manager, build_tool_confirm_request
    scope = dict(user_id=request.user_id, org_id=handler.org_id or None,
                 task_id=request.task_id, conversation_id=request.conversation_id)

    async def publish(request_id, expires_at, remaining):
        await ws_manager.send_to_task_or_user(request.task_id, request.user_id,
            build_tool_confirm_request(**{k: scope[k] for k in ('task_id','conversation_id')},
                message_id=request.message_id, tool_call_id=request_id, tool_name='generate_image',
                arguments=display, description=title, safety_level='dangerous',
                timeout=remaining, expires_at=expires_at), org_id=scope['org_id'])

    return await ChatToolMixin._wait_for_tool_confirmation(handler, scope=scope,
        tool_call_id=binding, binding_digest=binding, timeout=timeout, publish=publish)


async def confirm(handler, request, runtime, calls, operations, keys, budget):
    guard = input_guard(runtime)
    if not guard:
        raise TaskError('IMAGE_BATCH_INPUT_REQUIRED')
    guard()
    proof, quotes, title, display = _preview(runtime, calls, operations, keys)
    before = deepcopy(proof)
    timeout = min(60., budget.remaining) if budget else 60.
    if timeout <= 0:
        raise TimeoutError
    deadline = time.monotonic() + timeout
    binding = digest([str(runtime.task_id), str(request.user_id), str(request.conversation_id),
                      proof, quotes, title, display])
    from . import chat_grant
    authorization = await asyncio.to_thread(chat_grant.read, handler, request, runtime,
                                             proof, quotes, binding)
    if authorization is None and await request_confirmation(
            handler, request, binding, title, display, timeout) is not True:
        raise TaskError('IMAGE_BATCH_DECLINED')
    guard()
    if time.monotonic() >= deadline or _preview(runtime, calls, operations, keys) != (before, quotes, title, display):
        raise TaskError('IMAGE_BATCH_CHANGED')
    if 'proposed_items' in proof:
        proof['approved_items'] = proof.pop('proposed_items')
    if authorization is not None:
        operations.chat_grant = authorization
    operations.batch_approval = {k: dict(v, guard=guard, expires=deadline) for k,v in quotes.items()}


def require_approval(operations, key):
    runtime = operations.runtime
    ledger = getattr(runtime, 'checkpoint_base', {}).get('_media_decisions_v1', {})
    slot = ledger.get('bindings', {}).get(key, {})
    if slot.get('tool') != 'generate_image' or not slot.get('requires_review', True):
        return
    grant = getattr(operations, 'batch_approval', {}).get(key)
    if (not grant or grant['expires'] <= time.monotonic()
            or grant['arguments'] != operations.bindings[key].arguments_sha256):
        raise TaskError('IMAGE_BATCH_CONFIRMATION_REQUIRED')
    grant['guard']()
