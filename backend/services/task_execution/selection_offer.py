"""Compact model proposal for a previously authenticated selection."""
from dataclasses import replace
import json

from .chat_grant import selection_hint
from .reducer import digest

IMAGE = 'generate_image'
ACTION = 'execute_authorized_selection'
REPORT = 'submit_and_report'
HISTORY = '_image_selection_proposals_v1'


def current(runtime, request):
    raw = getattr(runtime, 'image_selection', None)
    if not raw or not selection_hint(runtime, request):
        return
    target = raw['target']
    if not target.get('compiled') or not target.get('pending'):
        return
    state = runtime.task_execution_state
    if state is None:
        from .direct_loop import followup_source
        from .contracts import TaskState
        source = followup_source(runtime)
        if not source:
            return
        state = TaskState.model_validate(source['state'])
    from .content_objects import is_current
    if str(state.root_task_id) != target['root'] or not is_current(state, target['artifact_id']):
        return
    for artifact in state.artifacts:
        if artifact.id == target['artifact_id'] and artifact.sha256 == target['sha256']:
            return raw, state, artifact


def phase(runtime, request):
    skills = getattr(runtime, 'skill_runtime', None)
    if not skills:
        return
    finished = None
    active = current(runtime, request)
    if active:
        _, state, artifact = active
        method = artifact.image_method
        if method and method.retire_on_complete and any(artifact.id in r.artifact_ids for r in state.results):
            candidate = skills.directory.get(method.skill_key)
            if (candidate and candidate.package_id == method.package_id and candidate.revision == method.revision
                    and candidate.skill_key not in skills.active):
                finished = method.skill_key
    skills.selection_completed_method = finished


def contract(scope, pending):
    props = {'action': {'type': 'string', 'enum': [REPORT, ACTION]}}
    if not scope['items']:
        props['items'] = dict(type='array', minItems=1, maxItems=scope['max_images'],
                              uniqueItems=True, items=dict(type='integer', enum=pending))
    return dict(type='object', properties=props, required=list(props), additionalProperties=False)


def progress(runtime, request, entry):
    """Stay scoped to native operations, even if a legacy tool result is unstructured."""
    from .request_resolution import current_image_effects
    operations, _ = current_image_effects(runtime, request)
    statuses = {op.invocation_id.removesuffix(':continued'): op.status for op in operations
                if op.invocation_id and op.receipt_ref and op.status in {'accepted', 'completed'}}
    receipt = {index: statuses.get(key, 'unverified') for key, index in entry['children'].items()}
    labels = {'accepted': '已受理，正在后台生成', 'completed': '已完成', 'unverified': '未核实受理，请查原单'}
    rows = '。'.join(f'第{i}稿{labels[status]}' for i, status in receipt.items())
    return (f'本次生图只涉及下列稿件，每稿一张。{rows}。其他稿件没有提交要求。'
            '以这些原单状态答复用户，不要重新发单。未完成时不能声称图片已经生成。')


def project(runtime, request, prepared, tools, messages):
    prepared.selection_offer = None
    active = current(runtime, request)
    if not active:
        return tools, messages
    raw, state, artifact = active
    target = raw['target']
    submitted = next((v for v in history_for(runtime).values() if v['selection'] == digest(raw)), None)
    if submitted:
        return [t for t in tools if t.get('function', {}).get('name') != IMAGE], [
            *messages, dict(role='system', content=progress(runtime, request, submitted))]
    from .reference_boundary import for_runtime
    from .content_objects import _load_record
    from .content_blocks import selected_blocks
    boundary = for_runtime(runtime)
    handle = boundary.catalog.contents.reverse.get(artifact.id)
    for i, tool in enumerate(tools or ()):
        if tool.get('function', {}).get('name') != IMAGE or not handle:
            continue
        internal = boundary.schema(tool)['function']
        props = internal['parameters']['properties']
        sources = props.get('confirmation_proposal', {}).get('enum', [])
        refs = props.get('content_source', {}).get('properties', {}).get('content_ref', {}).get('enum', [])
        if len(sources) != 1 or handle not in refs:
            continue
        entries = {}
        for index in raw['scope']['items'] or target['pending']:
            if index not in target['pending'] or str(index) not in target['compiled']:
                return tools, messages
            ref = dict(artifact_id=artifact.id, item_index=index, revision=target['revision'])
            _, record, item = _load_record(state, ref)
            blocks = [b.id for b in selected_blocks(record.document, item) if b.purpose == 'input'] if item.blocks else []
            ref.pop('artifact_id')
            if blocks:
                ref['block_ids'] = blocks
            entries[index] = dict(content_source=dict(content_ref=handle, **ref), confirmation_proposal=sources[0])
        schema = contract(raw['scope'], target['pending'])
        hint = selection_hint(runtime, request) + ('指定稿号已绑定。' if raw['scope']['items'] else '用items列出你选择的稿号。')
        hint += '若决定按授权生成，只调用一次generate_image。仅要求生成时用action=submit_and_report，整批受理后由系统回报进度；若还有其他工作需要你继续处理，用action=execute_authorized_selection。原稿、参考图和规格自动复用。无需重复激活写稿技能或再次确认。以实际受理回执为准。'
        prepared.selection_offer = (digest(raw), schema, internal, entries)
        result = list(tools)
        result[i] = dict(type='function', function=dict(name=IMAGE, description=hint, parameters=schema))
        return result, [*messages, dict(role='system', content=hint)]
    return tools, messages


def expand(runtime, request, prepared, calls, arguments):
    offer = getattr(prepared, 'selection_offer', None)
    if not offer or not calls or not any(c['name'] == IMAGE for c in calls) or not prepared.model_offer:
        return calls
    fingerprint, schema, internal, entries = offer
    visible = prepared.model_offer.functions.get(IMAGE, {})
    from services.tools.argument_validation import _decode_strict
    try:
        proposal = _decode_strict(calls[0]['arguments'])
    except (ValueError, TypeError, RecursionError):
        proposal = {}
    indices = proposal.get('items', list(entries))
    failure = None
    if visible.get('parameters') != schema:
        failure = 'IMAGE_SELECTION_OFFER_CHANGED'
    elif not current(runtime, request) or digest(runtime.image_selection) != fingerprint:
        failure = 'IMAGE_SELECTION_STALE'
    elif len(calls) != 1:
        failure = 'IMAGE_SELECTION_BATCH_INVALID'
    elif set(proposal) != set(schema['required']) or proposal.get('action') not in (REPORT, ACTION):
        failure = 'IMAGE_SELECTION_ARGUMENTS_INVALID'
    elif (not isinstance(indices, list) or not 0 < len(indices) <= runtime.image_selection['scope']['max_images']
          or not all(type(i) is int and i in entries for i in indices) or len(set(indices)) != len(indices)):
        failure = 'IMAGE_SELECTION_ITEMS_INVALID'
    if failure:
        prepared.model_offer = replace(prepared.model_offer, functions={}, unavailable=failure)
        prepared.model_visible_tools = {}
        return calls
    parent = calls[0]
    key = digest([fingerprint, parent['id'], proposal, digest(visible)])
    derived = [dict(name=IMAGE, id='sel_' + digest([key, i])[:28],
                    arguments=json.dumps(entries[i], ensure_ascii=False)) for i in indices]
    from .reference_boundary import for_runtime
    boundary = for_runtime(runtime)
    ledger = runtime.checkpoint_base.setdefault(HISTORY, {})
    ledger.setdefault(key, dict(parent=dict(id=parent['id'], name=IMAGE, arguments=parent['arguments']),
                                children={c['id']: i for c, i in zip(derived, indices)}, offer=digest(visible), selection=fingerprint,
                                bindings={c["id"]: digest(boundary.arguments(json.loads(c["arguments"]), tool=IMAGE))
                                          for c in derived}))
    prepared.model_offer = replace(prepared.model_offer, functions={**prepared.model_offer.functions, IMAGE: internal})
    prepared.model_visible_tools = prepared.model_offer.functions
    prepared.last_provider_output = None
    arguments.reset(derived)
    return derived


def history_for(runtime):
    checkpoint = getattr(runtime, 'checkpoint_base', {})
    initial = checkpoint.get('_task_followup_input_checkpoint') or {}
    return {**initial.get(HISTORY, {}), **checkpoint.get(HISTORY, {})}


def bind_public_offer(runtime, calls, definitions):
    # Only project a host-expanded item whose exact arguments and ordering
    # still match its parent. Handoff reuses the existing verified proof.
    ledger = runtime.checkpoint_base.get(HISTORY) or {}
    for key, entry in ledger.items():
        if not calls or [c['id'] for c in calls] != list(entry['children']):
            continue
        parent = entry['parent']
        if key != digest([entry['selection'], parent['id'], json.loads(parent['arguments']), entry['offer']]):
            continue
        if all(c['name'] == IMAGE and c['id'] in definitions
               and c['id'] == 'sel_' + digest([key, entry['children'][c['id']]])[:28]
               and digest(json.loads(c['arguments'])) == entry['bindings'][c['id']] for c in calls):
            definitions.update(dict.fromkeys(entry['children'], entry['offer']))


def aggregate(runtime, messages):
    windows = getattr(runtime, 'checkpoint_base', {}).get('_task_followup_window_history') or []
    history = {}
    for window in windows:
        history.update((window.get('checkpoint') or {}).get(HISTORY, {}))
    history.update(history_for(runtime))
    if not history:
        return messages
    result = []
    offset = 0
    while offset < len(messages):
        row = messages[offset]
        offset += 1
        calls = row.get('tool_calls') or []
        ids = [c.get('id') or '' for c in calls]
        entry = next((v for v in history.values() if ids and {i.removesuffix(':continued') for i in ids} == set(v['children'])), None)
        receipts = messages[offset:offset + len(ids)]
        if (not entry or len(receipts) != len(ids) or any(r.get('role') != 'tool' for r in receipts)
                or {r.get('tool_call_id') for r in receipts} != set(ids)):
            result.append(row)
            continue
        # The pre-adoption exchange is an internal transfer, not a second proposal.
        if (all('pending_handoff' in str(r['content']) for r in receipts)
                and any({c.get('id') for c in m.get('tool_calls') or []} == {i + ':continued' for i in ids}
                        for m in messages[offset + len(ids):])):
            offset += len(ids)
            continue
        p = entry['parent']
        result.append(dict(row, tool_calls=[dict(id=p['id'], type='function',
            function=dict(name=IMAGE, arguments=p['arguments']))]))
        items = [dict(item_index=entry['children'][r['tool_call_id'].removesuffix(':continued')], receipt=r['content']) for r in receipts]
        result.append(dict(role='tool', tool_call_id=p['id'], content=json.dumps(items, ensure_ascii=False)))
        offset += len(ids)
    return result


def owns_receipt(runtime):
    """Never let a compact batch fall through to the legacy single-image closer."""
    raw = getattr(runtime, 'image_selection', None)
    return bool(raw and any(v.get('selection') == digest(raw) for v in history_for(runtime).values()))


def accepted_receipt(runtime, request):
    """Only finalize when the model delegated the receipt and every child is proven."""
    from .direct_loop import pending_plan_steps
    from .request_resolution import current_image_effects
    from .user_changes import has_unprocessed_input
    active = current(runtime, request)
    if not active or not runtime.task_execution_state or has_unprocessed_input(runtime):
        return
    raw, state, _ = active
    if pending_plan_steps(state):
        return
    matches = [v for v in history_for(runtime).values() if v['selection'] == digest(raw)]
    if len(matches) != 1 or json.loads(matches[0]['parent']['arguments']).get('action') != REPORT:
        return
    children = matches[0]['children']
    indices = sorted(children.values())
    target = raw['target']
    decisions = (runtime.checkpoint_base.get('_media_decisions_v1') or {}).get('items', [])
    if not any(d.get('tool') == IMAGE and d.get('owner_task_id') == str(runtime.task_id)
               and d.get('message_sha256') == raw['message_sha256']
               and all(d.get(k) == target[k] for k in ('artifact_id', 'object_key', 'revision'))
               and sorted(d.get('approved_items', [])) == indices for d in decisions):
        return
    operations, reused = current_image_effects(runtime, request)
    if (not children or reused or len(operations) != len(children)
            or len(set(indices)) != len(children) or len({op.receipt_ref for op in operations}) != len(children)
            or any(op.status != 'accepted' or not op.receipt_ref or not op.invocation_id
                   or str(op.owner_task_id) != str(runtime.task_id) for op in operations)
            or {op.invocation_id.removesuffix(':continued') for op in operations} != set(children)):
        return
    for op in operations:
        index = children[op.invocation_id.removesuffix(':continued')]
        if not any(b.call_id == op.invocation_id and b.step_id == op.step_id
                   and b.media_slot == f"{target['object_key']}:{index}" for b in state.call_bindings):
            return
    key = digest(sorted(op.id for op in operations))
    return key, '第' + '、'.join(map(str, indices)) + '稿各一张，已受理，正在后台生成。结果会在本次对话中显示。'
