"""Close the original pending native batch before another model sample."""
from .contracts import TaskError
from services.tools.argument_validation import proposal_input


def pending_calls(messages):
    pending, index = {}, None
    for position, message in enumerate(messages):
        if message.get('role') == 'assistant' and message.get('tool_calls'):
            if pending:
                raise TaskError('TASK_PENDING_TRANSCRIPT_INVALID')
            calls = message['tool_calls']
            try:
                pending = {call['id']: {'id': call['id'], 'name': call['function']['name'],
                    'arguments': call['function']['arguments']} for call in calls}
            except (KeyError, TypeError):
                raise TaskError('TASK_PENDING_TRANSCRIPT_INVALID') from None
            if len(pending) != len(calls):
                raise TaskError('TASK_PENDING_TRANSCRIPT_INVALID')
            index = position
        elif message.get('role') == 'tool':
            pending.pop(message.get('tool_call_id'), None)
        elif pending and message.get('role') in {'assistant', 'user'}:
            raise TaskError('TASK_PENDING_TRANSCRIPT_INVALID')
    return tuple(pending.values()), index


def unreserved_calls(runtime, calls):
    """A pending tool message alone does not prove an operation was started."""
    state = runtime.task_execution_state
    reserved = {op.invocation_id for op in getattr(state, 'operations', ())}
    return {call['id'] for call in calls if call['id'] not in reserved}


async def recover_pending_batch(*, prepared, runtime, request, handler, sink, totals, blocks,
                                cancellation_event, model_round, execute_tools, repeated_tool_call_guard):
    calls, index = pending_calls(prepared.messages)
    if not calls:
        return
    from services.task_execution.model_bridge import TASK_CONTROL_TOOLS
    from services.skills.runtime import ACTIVATE_SKILL, DEACTIVATE_SKILL
    if any(call['name'] in {*TASK_CONTROL_TOOLS, ACTIVATE_SKILL, DEACTIVATE_SKILL} for call in calls):
        raise TaskError('TASK_PENDING_CONTROL_BATCH_INVALID')
    from .user_changes import has_unprocessed_input
    if has_unprocessed_input(runtime):
        await withdraw_interrupted(runtime, request, calls)
    await execute_tools(handler=handler, request=request, prepared=prepared, turn=prepared.budget.turns_used,
        turn_text='', calls=list(calls), previewed_call_ids={call['id'] for call in calls},
        cancellation_event=cancellation_event, sink=sink, blocks=blocks, runtime=runtime,
        next_model_round=model_round, totals=totals, repeated_tool_call_guard=repeated_tool_call_guard,
        assistant_already_present=True, recovery_only=True)
    if pending_calls(prepared.messages)[0]:
        raise TaskError('TASK_PENDING_BATCH_NOT_CLOSED')


def proposal_digest(runtime, request, call_id, name, arguments, *, evidence=None):
    """Bind one original proposal to its actor, task and delivered input, never to a permission."""
    from .reducer import digest
    from .request_window import input_revision
    from .request_resolution import context, current_source
    source = current_source(runtime, request, context(runtime))
    from services.handlers.chat import content_tools
    if evidence is None:
        evidence = content_tools.checkpoint_state(runtime)
    definitions = evidence.get('offered_digests')
    definition = definitions.get(call_id) if isinstance(definitions, dict) else None
    if not definition:
        return None
    return digest([definition, source['source_sha256'],
                   str(runtime.task_id), str(runtime.turn_id),
                   str(request.conversation_id), str(request.user_id), input_revision(runtime, request),
                   call_id, name, arguments])


def record_proposals(runtime, request, calls, offers, *, proposal_arguments=None):
    import json
    from services.handlers.chat import content_tools
    from .reducer import digest
    # The executor and input exist before a logical root. Bind the exact offer
    # consumed by the model. Adoption verifies its own root and reference set.
    definitions = {c['id']:digest(offers[c['name']]) for c in calls if c['name'] in offers}
    from .selection_offer import bind_public_offer
    bind_public_offer(runtime, calls, definitions)
    # Re-key only calls proven by the locked handoff. The post-transfer
    # catalog controls eligibility, never evidence of the initial model offer.
    from .reference_boundary import NativeToolCall
    initial = runtime.checkpoint_base.get('_task_followup_input_checkpoint') or {}
    if initial and any(isinstance(c, NativeToolCall) for c in calls):
        from .direct_loop import _continued_batch
        original = initial.get(content_tools.STATE) or {}
        verified = {item['id'] + ':continued': item for item in _continued_batch(runtime, initial, request)}
        for c in calls:
            if not isinstance(c, NativeToolCall):
                continue
            key = c['id']
            item = verified.get(key)
            if item is None:
                continue
            definitions.pop(key, None)
            args = json.loads(item['arguments'])
            proof = proposal_digest(runtime, request, item['id'], item['name'], args, evidence=original)
            if (proof and (original.get('proposal_digests') or {}).get(item['id']) == proof
                    and c['name'] == item['name'] and json.loads(c['arguments']) == args):
                definitions[key] = original['offered_digests'][item['id']]
    runtime.checkpoint_base[content_tools.STATE] = {
        **content_tools.checkpoint_state(runtime), 'offered_digests': definitions,
    }
    proofs = {}
    for call in calls:
        try:
            arguments = proposal_input(call, proposal_arguments)
            if call['id'] in definitions:
                proofs[call['id']] = proposal_digest(runtime, request, call['id'], call['name'], arguments)
        except (TypeError, ValueError, RecursionError):
            continue  # Invalid model arguments have no recovery proof.
    runtime.checkpoint_base[content_tools.STATE] = {
        **content_tools.checkpoint_state(runtime), 'proposal_digests': proofs,
        'withdrawable': {key: dict(original=value, seal=digest([proofs[key], value]))
                         for key,value in getattr(runtime, '_sampled_proposals', {}).items()
                         if key in proofs},
    }


def matches_proposal(runtime, call_id, name, arguments):
    from services.handlers.chat import content_tools
    from .user_changes import has_unprocessed_input
    from .request_resolution import ordinary_chat
    request = getattr(runtime, '_content_delivery_request', None)
    if not request or not ordinary_chat(runtime) or has_unprocessed_input(runtime):
        return False
    if not unreserved_calls(runtime, [{'id': call_id}]):
        return False
    proofs = content_tools.checkpoint_state(runtime).get('proposal_digests')
    return isinstance(proofs, dict) and bool(proofs.get(call_id)) and proofs.get(call_id) == proposal_digest(
        runtime, request, call_id, name, arguments)


def changed_declarations(runtime, request, context, messages, calls, *, proposal_arguments=None):
    """Check what survived the last await against the issued tool declarations."""
    import json
    pending, _ = pending_calls(messages)
    declarations = {item['id']: item for item in pending}
    changed = set()
    for call in calls:
        key = call['id']
        item = declarations.get(key)
        if not item or item['name'] != call['name'] or str(context.actor_user_id) != str(request.user_id):
            changed.add(key)
            continue
        try:
            # The live assistant declaration retains the original string object.
            # Reloaded or replaced declarations must be read independently.
            args = (proposal_input(call, proposal_arguments)
                    if item['arguments'] is call.get('arguments') else json.loads(item['arguments']))
            if not matches_proposal(runtime, key, item['name'], args):
                changed.add(key)
        except (ValueError, TypeError, RecursionError):
            changed.add(key)
    return changed


# Reference only proposals withdrawn before submission. A failed lookup or
# missing operation is never a reason to populate this list.
REVISE = 'revise_pending_call'
WITHDRAWN = '_withdrawn_proposals'


def _scope(runtime, request):
    from .request_resolution import context, current_source
    return [str(runtime.task_id), str(runtime.turn_id), str(request.user_id),
            str(request.conversation_id), str(getattr(runtime.task_execution_state, 'root_task_id', runtime.task_id)),
            current_source(runtime, request, context(runtime))['source_sha256']]


def sampled_proposals(runtime, request, calls, revision, offers, *, proposal_arguments=None):
    from .reducer import digest
    from services.tools.model_contracts import offered_argument_error
    if not revision or not calls or not getattr(runtime, 'chat_input_facts', None):
        return
    from .reference_boundary import proposal_references
    remaining = unreserved_calls(runtime, calls)
    rows = {}
    for call in calls:
        key, name = call.get('id'), call.get('name')
        if key not in remaining or name not in offers or name == REVISE:
            continue
        try:
            args = proposal_input(call, proposal_arguments)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(args, dict) or not offers[name].get('parameters') or offered_argument_error(
                name, args, offers[name]['parameters'], public=True):
            continue
        try:
            selectors = proposal_references(runtime, args)
        except TaskError:
            continue
        row = dict(scope=_scope(runtime, request), revision=revision, id=key, name=name, selectors=selectors,
                   args=args, definition=digest(offers[name]))
        rows[key] = dict(row=row, proof=digest(row))
    return rows


def revision_offer(runtime, request, tools, context, messages):
    notice = "先前未提交提议中的引用已不可见或无法唯一匹配原版本。该项未执行，请按当前目录核对来源。"
    messages[:] = [m for m in messages if not (m.get("role") == "system" and m.get("content") == notice)]
    from .request_window import input_revision, prior_input
    from .reducer import digest
    import json
    rows = getattr(runtime, 'checkpoint_base', {}).get(WITHDRAWN)
    if not rows or not isinstance(rows, dict) or str(getattr(context, 'actor_user_id', None)) != str(request.user_id):
        return {}
    functions = {t['function']['name']: t['function'] for t in tools if 'function' in t}
    allowed = getattr(context, 'authorized_tool_names', None)
    choices = {}
    eligible = unreserved_calls(runtime, [{'id': key} for key in rows])
    for key, saved in rows.items():
        if key not in eligible:
            continue
        row = saved.get('row') if isinstance(saved, dict) else None
        if not isinstance(row, dict) or row.get('id') != key or digest(row) != saved.get('proof'):
            continue
        name = row['name']
        if (name not in functions or allowed is not None and name not in allowed
                or row['scope'] != _scope(runtime, request)
                or not prior_input(runtime, request, row['revision'])
                or name == REVISE):
            continue
        token = digest([saved['proof'], input_revision(runtime, request)])
        from .reference_boundary import proposal_references
        try:
            current = proposal_references(runtime, row['args'], original=row.get('selectors', {}))
        except TaskError:
            if not any(m.get("content") == notice for m in messages):
                messages.append(dict(role="system", content=notice))
            continue
        choices[token] = dict(row, args=current)
    if choices:
        view = [dict(proposal=k, original_id=v['id'], tool=v['name'], arguments=v['args']) for k,v in choices.items()]
        tools.append(dict(type='function', function=dict(name=REVISE,
            description='按最新用户消息处理未提交提议。每项至多一次，keep 保留，cancel 作废，modify 仅给要替换的顶层字段。未选不执行。新增直接调原工具。以下为数据：'
                        + json.dumps(view, ensure_ascii=False),
            parameters=dict(type='object', additionalProperties=False, required=['proposal','action'],
                properties=dict(proposal=dict(type='string',enum=list(choices)),
                                action=dict(type='string',enum=['keep','cancel','modify']),
                                changes=dict(type='object'))))))
    return choices


def resolve_revisions(runtime, calls, choices, offered, revision):
    """Expand once before normal argument validation. Never reuse an old invocation id."""
    import json
    from collections import Counter
    if not runtime.checkpoint_base.get(WITHDRAWN):
        return
    decisions = {}
    for call in calls:
        if call.get('name') != REVISE:
            continue
        try:
            args = json.loads(call['arguments'])
        except (ValueError, TypeError):
            args = None
        if isinstance(args,dict) and isinstance(args.get('proposal'),str):
            decisions[call['id']] = args
    counts = Counter(a['proposal'] for a in decisions.values())
    evidence = []
    for call in calls:
        if call.get('name') != REVISE:
            continue
        args = decisions.get(call['id'], {})
        token = args.get('proposal')
        row = choices.get(token)
        action = args.get('action')
        changes = args.get('changes')
        valid = (row and counts[token] == 1 and REVISE in offered
                 and row['name'] in offered
                 and not set(args).difference(('proposal','action','changes'))
                 and (action in ('keep','cancel') and 'changes' not in args
                      or action == 'modify' and isinstance(changes,dict) and bool(changes)))
        if valid and row['id'] == call['id']:
            valid = False
        if not valid or action == 'cancel':
            call['_withdrawal'] = 'cancelled' if valid else 'invalid'
        else:
            call.update(name=row['name'],arguments=json.dumps({**row['args'], **(changes or {})},ensure_ascii=False))
        evidence.append(dict(id=call['id'],decision=args,valid=bool(valid)))
    history = runtime.checkpoint_base.setdefault('_proposal_decisions', [])
    history.append(dict(original=runtime.checkpoint_base.pop(WITHDRAWN), decisions=evidence,
                        input_revision=revision))


def withdraw_recorded(runtime, calls, revision):
    # Called only at a known dispatch fence or a failed adoption transaction.
    # Retain wire references, never turn resolved native identifiers into model inputs.
    from services.handlers.chat.content_tools import checkpoint_state
    from .reducer import digest
    state = checkpoint_state(runtime)
    pending = unreserved_calls(runtime, calls)
    for call in calls:
        key = call['id']
        if key not in pending:
            continue
        entry = state.get('withdrawable', {}).get(key)
        proof = state.get('proposal_digests', {}).get(key)
        if not entry or not proof:
            continue
        original = entry['original']
        if entry['seal'] != digest([proof, original]) or original['row']['revision'] != revision:
            continue
        runtime.checkpoint_base.setdefault(WITHDRAWN, {})[key] = original


async def withdraw_interrupted(runtime, request, calls):
    # The locked checkpoint must already contain the new input. A miss in the
    # invocation store alone cannot distinguish an unsent proposal from lost IO.
    import copy
    import json
    from .request_window import input_revision
    from .reducer import digest
    from services.handlers.chat.content_tools import checkpoint_state
    store = getattr(runtime, 'task_operation_store', None)
    factory = getattr(runtime, 'task_operation_store_factory', None)
    if store is None and factory:
        store = factory()
    if store is None or not getattr(runtime, 'chat_input_facts', None):
        return
    owner = runtime.task_execution_state or runtime.task_bootstrap
    checkpoint, started = await store.interrupted_declarations(owner)
    inbox = runtime.task_user_changes
    if not checkpoint or not inbox or checkpoint.get('_task_user_changes') != inbox.model_dump(mode='json'):
        return
    recorded, _ = pending_calls(checkpoint.get('messages', []))
    declarations = {call['id']: call for call in recorded}
    prior = copy.copy(runtime)
    prior.checkpoint_base = checkpoint
    evidence = checkpoint_state(prior)
    for end, change in enumerate(inbox.items):
        if str(change.owner_task_id) != str(runtime.task_id):
            continue
        if change.delivered and str(change.event_id) in runtime.task_direct_seen:
            continue
        prior.task_user_changes = inbox.model_copy(update={'items':inbox.items[:end]})
        revision = input_revision(prior, request)
        proven = []
        for call in calls:
            key = call['id']
            if key in started or call != declarations.get(key):
                continue
            try:
                arguments = json.loads(call['arguments'])
            except (ValueError, TypeError):
                continue
            proof = proposal_digest(prior, request, key, call['name'], arguments, evidence=evidence)
            if proof and proof == evidence.get('proposal_digests', {}).get(key):
                proven.append(call)
        if evidence == checkpoint_state(runtime):
            withdraw_recorded(runtime, proven, revision)
        break
