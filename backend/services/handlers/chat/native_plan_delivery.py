"""Replayable text projection of an already persisted native ready plan."""
from copy import deepcopy
import hashlib

from services.task_execution.content_delivery import MAX_BYTES, input_revision
from services.task_execution.contracts import TaskError

KEY = '_native_plan_text_delivery_v1'


def _current(runtime, request):
    if runtime is None:
        return None
    request = request or getattr(runtime, '_content_delivery_request', None)
    value = runtime.checkpoint_base.get(KEY)
    owner = str(getattr(request, 'task_id', None) or runtime.task_id)
    if (not isinstance(value, dict) or value.get('owner_task_id') != owner
            or value.get('input_revision') != input_revision(runtime, request)):
        return None
    return value


def _delivery_id(value):
    identity = ':'.join(str(value.get(k, '')) for k in (
        'owner_task_id', 'input_revision', 'plan_id', 'plan_revision', 'sha256'))
    return 'native-plan-delivery:' + hashlib.sha256(identity.encode()).hexdigest()


def evidence(runtime, request=None, *, blocks=None):
    value = _current(runtime, request)
    if value is None:
        return {'state': 'missing', 'publication': 'pending'}
    if value.get('version') != 1 or value.get('phase') not in {'pending', 'committed'}:
        return {'state': 'unconfirmed', 'publication': 'pending'}
    text = value.get('text')
    if (not value.get('plan_id') or not isinstance(text, str) or not text
            or len(text.encode()) > MAX_BYTES
            or hashlib.sha256(text.encode()).hexdigest() != value.get('sha256')):
        raise TaskError('PLANNER_DELIVERY_CONTENT_CHANGED')
    published = value['phase'] == 'committed'
    if blocks is not None:
        published = published and any(_matches(b, value)
            and (not b.get('content_delivery_id') or b.get('content_incomplete') is False) for b in blocks)
    return {'state': 'complete', 'publication': 'committed' if published else 'pending',
            'plan_id': value['plan_id'], 'plan_revision': value.get('plan_revision'),
            'sha256': value['sha256'], 'delivery_id': _delivery_id(value)}


def _matches(block, value):
    if block.get('type') != 'text' or block.get('text') != value['text']:
        return False
    if block.get('content_artifact_id'):
        return False
    return (block.get('content_delivery_id') == _delivery_id(value)
            or not block.get('content_delivery_id') and block.get('content_delivery_final') is True)


def stage(runtime, request, results):
    if runtime is None or len(results) != 1:
        return
    call, result, is_error, _ = results[0]
    if call['name'] != 'plan_ecommerce_images' or is_error:
        return
    from .content_tools import image_writing_only_request, requires_continued_delivery
    if (not image_writing_only_request(request, runtime)
            or requires_continued_delivery(request, runtime)
            or any(not getattr(item, 'delivered', False) for item in
                   getattr(getattr(runtime, 'task_user_changes', None), 'items', ()))
            or getattr(runtime, '_steer_messages', ())):
        return
    metadata = getattr(result, 'metadata', {})
    text = metadata.get('server_plan_text')
    payloads = getattr(getattr(result, 'raw', result), 'emit_payloads', ())
    ready = next((p for p in payloads
                  if isinstance(p, dict) and p.get('kind') == 'ecom_plan'
                  and p.get('status') == 'ready' and p.get('plan_id')), None)
    if metadata.get('status') != 'ready' and ready is None:
        return
    if (not metadata.get('plan_id')
            or metadata.get('server_plan_owner_task_id') != str(request.task_id)
            or not isinstance(text, str) or not text or len(text.encode()) > MAX_BYTES):
        # A legacy persisted ready receipt can lack server metadata. Its reference
        # proves neither the text nor its scope; never ask the model to recreate it.
        previous = _current(runtime, request)
        runtime.checkpoint_base[KEY] = {**(previous or {}), 'version': 1,
            'phase': 'unconfirmed', 'owner_task_id': str(request.task_id),
            'input_revision': input_revision(runtime, request), **({'source_call_id': call['id']} if call.get('id') else {})}
        return
    value = {'version': 1, 'phase': 'pending', 'owner_task_id': str(request.task_id),
             'input_revision': input_revision(runtime, request), 'plan_id': metadata['plan_id'],
             'text': text, 'sha256': hashlib.sha256(text.encode()).hexdigest(),
             **({'source_call_id': call['id']} if call.get('id') else {})}
    revision = metadata.get('revision')
    if type(revision) is int and revision > 0:
        value['plan_revision'] = revision
    previous = _current(runtime, request)
    changed_revision = (previous and previous.get('plan_revision') is not None
                        and value.get('plan_revision') is not None
                        and previous['plan_revision'] != value['plan_revision'])
    if previous and (changed_revision or any(previous.get(k) != value.get(k) for k in ('plan_id', 'sha256'))):
        # Preserve the original delivery. The other plan and tool result remain
        # in their native stores; a single slot cannot prove both are delivered.
        runtime.checkpoint_base[KEY] = {**previous, 'phase': 'unconfirmed'}
        return
    if previous and previous.get('phase') == 'committed':
        return
    runtime.checkpoint_base[KEY] = value


async def deliver(runtime, request, blocks, sink, totals, *, commit=None):
    if runtime is None:
        return False
    value = _current(runtime, request)
    if value is None:
        old = runtime.checkpoint_base.get(KEY)
        if isinstance(old, dict) and old.get('phase') in {'pending', 'committed'}:
            runtime.checkpoint_base[KEY] = {**old, 'phase': 'superseded'}
        return False
    observed = evidence(runtime, request)
    if observed['state'] == 'unconfirmed':
        raise TaskError('PLANNER_DELIVERY_SOURCE_UNCONFIRMED')
    before, old_blocks, old_text = deepcopy(value), deepcopy(blocks), totals.text
    sequence = runtime.replay_save_sequence
    existing = next((b for b in blocks if _matches(b, value)), None)
    block = {'type': 'text', 'text': value['text'], 'content_delivery_final': True,
             'content_delivery_id': observed['delivery_id'], 'content_incomplete': False}
    if existing is None:
        blocks.append(block)
    else:
        existing.update(block)
        block = existing
    if not totals.text.endswith(value['text']):
        totals.text += value['text']
    runtime.checkpoint_base[KEY] = {**value, 'phase': 'committed'}
    try:
        if commit is not None:
            await commit()
            if runtime.replay_save_sequence == sequence:
                raise TaskError('PLANNER_DELIVERY_NOT_SAVED')
    except BaseException:
        if runtime.replay_save_sequence == sequence:
            runtime.checkpoint_base[KEY] = before
            blocks[:] = old_blocks
            totals.text = old_text
        raise
    # Publication can be retried after a committed checkpoint. The stable ID
    # updates the original block instead of adding another reply on reconnect.
    await sink.on_block(block)
    return True
