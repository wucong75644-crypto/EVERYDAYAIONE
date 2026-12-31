"""Link only host-proven, undispatched image failures to a durable native receipt."""
from collections import Counter
import json

from services.task_execution import item_confirmation
from services.task_execution.reducer import digest
from services.public_tool_steps import can_resolve, _restricted

_WAIT = '_waiting_image_slot'


def _slot(source, artifact, revision, index):
    return digest([source, artifact, revision, index])


def waiting_slots(runtime, request, calls, gates):
    """Capture actual waiting slots before native compilation removes the reference."""
    from services.task_execution.contracts import TaskError
    from services.task_execution.content_source import call_state
    from services.task_execution.content_objects import _load_record, is_current
    waiting = {}
    for call in calls:
        if (call['name'] != 'generate_image'
                or gates.get(call['id'], (None,))[0] != 'CHAT_MEDIA_AWAITING_USER'):
            continue
        source = item_confirmation._proposal_source(runtime, request)
        if not source:
            continue
        try:
            ref = json.loads(call['arguments'])['content_source']
            state = call_state(runtime, call)
            if not state or not is_current(state, ref['artifact_id']):
                continue
            artifact, record, _ = _load_record(state, {k: ref[k] for k in (
                'artifact_id', 'item_index', 'sha256', 'revision', 'plan_id') if k in ref})
            if record.confirmation_tool == call['name'] and ref['item_index'] in record.confirmation_items:
                waiting[call['id']] = _slot(source, artifact.id, record.revision, ref['item_index'])
        except (TypeError, ValueError, KeyError, TaskError):
            continue
    return waiting


def mark_waiting(block, waiting):
    key = block.get('tool_call_id')
    if (key in waiting and block.get('type') == 'tool_step' and block.get('status') == 'error'
            and block.get('tool_name') == 'generate_image' and not _restricted(block)
            and block.get('execution_status') in (None, 'not_started')):
        block.update(execution_status='not_started', business_facts=dict(
            business_status='not_started', dispatch='not_started', submission_state='not_dispatched',
            coverage='unknown'))
        block[_WAIT] = waiting[key]
        return True
    return False


def _approved_slots(runtime, request, keys):
    # Only keys which survived image_batch.confirm are eligible.
    from services.task_execution.user_changes import turn_events
    ledger = runtime.checkpoint_base.get('_media_decisions_v1', {})
    events = turn_events(runtime)
    source = item_confirmation._proposal_source(runtime, request)
    if not source or not events:
        return {}
    proofs = [p for p in ledger.get('items', ()) if p.get('event_id') == str(events[-1].event_id)
              and p.get('owner_task_id') == str(runtime.task_id) and p.get('tool') == 'generate_image'
              and p.get('message_sha256') == events[-1].message_sha256 and 'approved_items' in p]
    if len(proofs) != 1:
        return {}
    proof, = proofs
    bindings = ledger.get('bindings', {})
    slots = {}
    for key in keys:
        row = bindings.get(key, {})
        if (not row.get('compiled_arguments_sha256') or not row.get('requires_review', True)
                or any(row.get(k) != proof[k] for k in ('tool', 'artifact_id', 'object_key', 'revision'))
                or row['item_index'] not in proof['approved_items']):
            return {}
        slots[key] = _slot(source, row['artifact_id'], row['revision'], row['item_index'])
    return slots


def resolved_steps(runtime, request, blocks, results, batch_keys, guard):
    state = getattr(runtime, 'task_execution_state', None)
    if not state or not (batch_keys or getattr(guard, 'corrections', None)):
        return []
    images = [r for r in results if r[0]['name'] == 'generate_image']
    steps = [b for b in blocks if b.get('type') == 'tool_step']
    counts = Counter(b.get('tool_call_id') for b in steps)
    unique = {b['tool_call_id']: b for b in steps if b.get('tool_call_id') and counts[b['tool_call_id']] == 1
              and b.get('tool_name') == 'generate_image' and not b.get('internal_image_repair')
              and not _restricted(b)}
    approved = _approved_slots(runtime, request, batch_keys) if batch_keys else {}
    if batch_keys and (set(approved) != batch_keys or {call['id'] for call, *_ in images} != batch_keys):
        return []
    changes = []
    for call, result, failed, _ in images:
        key = call['id']
        block = unique.get(key)
        if failed or not block or not can_resolve(block):
            return []
        ops = [op for op in state.operations if op.invocation_id == key]
        if len(ops) != 1:
            return []
        op, = ops
        child = (getattr(result, 'metadata', None) or {}).get('task_id')
        if (not child or op.tool_name != call['name'] or str(op.owner_task_id) != str(runtime.task_id)
                or str(op.owner_turn_id) != str(runtime.turn_id) or op.status not in ('accepted', 'completed')
                or op.receipt_ref != 'task:' + str(child)):
            return []
        if key in approved:
            prior = [b.get('tool_call_id') for b in steps if b.get(_WAIT) == approved[key]]
        elif guard and guard.repair and guard.repair.get('dispatch_reserved') and guard.repair.get('done'):
            reserved = guard.repair.get('dispatch_calls', ())
            if not any(c['id'] == key and c['name'] == call['name'] for c in reserved):
                continue
            prior = [guard.corrections.get(key)]
        else:
            continue
        if len(prior) != 1 or prior[0] not in unique:
            continue
        old = unique[prior[0]]
        old_facts = old.get('business_facts') or {}
        if (old_facts.get('dispatch') not in (None, 'not_started')
                or old_facts.get('business_status') not in (None, 'not_started')
                or old_facts.get('submission_state') not in (None, 'not_dispatched', 'not_started')):
            continue
        if (steps.index(old) >= steps.index(block) or old.get('status') != 'error'
                or old.get('execution_status') != 'not_started'
                or any(prior[0] in (b.get('resolves_tool_call_ids') or ()) for b in steps)):
            continue
        changes.append((block, prior[0]))
    if len({key for _, key in changes}) != len(changes):
        return []
    for block, key in changes:
        block['resolves_tool_call_ids'] = [key]
    return [block for block, _ in changes]
