"""Current-request obligations shared by text closure and model completion.

This derives mechanical facts only. Native ledgers still own dispatch, waiting,
authorization and the verification of physical results.
"""
from .reducer import digest
from .action_target_contract import IMAGE_EXECUTION_INTENTS


def clarification_candidate(state):
    """Wait for input without losing the native receipt continuation path."""
    if state is None or state.status != 'active':
        return state
    if any(op.status in {'reserved', 'accepted', 'uncertain'} for op in state.operations):
        from .direct_loop import end_candidate
        return end_candidate(state)
    return state.model_copy(update={'revision': state.revision + 1, 'status': 'waiting_input'})


def question_events(runtime):
    return sorted(str(item.event_id) for item in
        getattr(getattr(runtime, 'task_user_changes', None), 'items', ()))


def awaiting_user_input(runtime, request=None):
    from .content_delivery import input_revision
    checkpoint = getattr(runtime, 'checkpoint_base', {}) or {}
    response = checkpoint.get('_request_response_v1') or {}
    if response.get('purpose') != 'clarification' or not response.get('waiting_for_input'):
        return False
    if response.get('input_revision') == input_revision(runtime, request):
        return True
    # Receipt continuations preserve opaque source facts in SQL. A fresh user
    # followup replaces this response; a steer invalidates its prior decision.
    incoming = checkpoint.get('_continuation_input') or {}
    state = getattr(runtime, 'task_execution_state', None)
    return bool(state and incoming.get('logical_task_id') == response.get('root_task_id') == str(state.root_task_id)
        and question_events(runtime) == response.get('question_event_ids', []))


def delivery_blocked(runtime):
    from .requirement_changes import blocked
    from .requirement_review import coverage_blocked
    inbox = getattr(runtime, 'task_user_changes', None)
    return bool(getattr(runtime, 'task_unreviewed_changes', ()) or blocked(runtime)
        or coverage_blocked(runtime) or inbox and any(not item.delivered for item in inbox.items))


def delivery_required(runtime, request, kind, *, selected_action=()):
    """A correction changes the chosen action, not the user's outstanding outputs."""
    from .request_window import projection
    from .request_resolution import binding
    current = projection(runtime, request)
    explicit = (current.get('request_context') or {}).get('deliveries', ())
    return kind in explicit or (current.get('intent') in selected_action
                                and not (binding(runtime) or {}).get('proposal'))


def active_image_effects(runtime, request, *, effects=None):
    """Real receipts remain visible even when no more submissions are due."""
    from .request_resolution import binding, current_image_effects, ordinary_chat
    required = delivery_required(runtime, request, 'image', selected_action=IMAGE_EXECUTION_INTENTS)
    if effects is None:
        if not required and not ordinary_chat(runtime) and not (binding(runtime) or {}).get('proposal'):
            return None
        effects = current_image_effects(runtime, request)
    return effects if required or any(effects) else None


def image_progress(runtime, request):
    """Count outstanding submissions separately from verified published results."""
    from .request_resolution import binding, ordinary_chat
    effects = active_image_effects(runtime, request)
    if effects is None:
        return None
    operations, reused = effects
    covered_steps = {op.step_id for op in operations if op.status != 'failed_before_dispatch'}
    ordinary = ordinary_chat(runtime)
    if ordinary:
        # An ordinary selection is not a batch order. Count only native slots.
        owner = str(runtime.task_id)
        target = {}
    else:
        from .request_window import action
        from .item_confirmation import directive
        selected = binding(runtime)
        if not selected:
            return None
        owner = selected['execution_task_id']
        media = directive(request, runtime)
        target = selected.get('target') or {}
        indices = set(target.get('item_indices', ()))
        if media.wait_all:
            indices &= set(media.approved)
        elif media.wait_for:
            indices -= set(media.wait_for) - set(media.approved)
        frozen = action(runtime, request)
        if target.get('kind') == 'content':
            expected = len(indices)
        elif media.wait_all:
            expected = len(media.approved)
        elif media.wait_for and not (frozen and frozen.image_count):
            from .content_delivery import receipt
            authored = receipt(runtime, request)['saved_item_count']
            expected = len(set(range(1, authored + 1)) - set(media.wait_for) | set(media.approved))
        else:
            expected = frozen.image_count if frozen and frozen.image_count else 1
    state = getattr(runtime, 'task_execution_state', None)
    published_steps = set()
    count_steps = len
    if state is not None:
        current_steps = {b.step_id for b in state.call_bindings if b.tool_name == 'generate_image'
            and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))}
        reused_steps = {a.step_id for a in state.artifacts if a.kind == 'image' and a.image_reuse is not None
            and a.step_id in current_steps and str(a.delivery_task_id) == owner}
        completed_receipts = {(op.step_id, op.invocation_id, op.receipt_ref)
                              for op in operations if op.status == 'completed'}
        published_steps = reused_steps | {a.step_id for a in state.artifacts if a.kind == 'image'
            and (a.step_id, a.source_call_id, f'task:{a.source_task_id}') in completed_receipts}
        covered_steps |= reused_steps
        if target.get('kind') == 'content' and indices:
            from .content_objects import objects, ContentRecord
            artifact = next((a for a in objects(state) if a.id == target.get('artifact_id')), None)
            slots = {b.step_id: b.media_slot for b in state.call_bindings if b.step_id in covered_steps and b.media_slot}
            if artifact is not None and slots:
                record = ContentRecord.model_validate_json(artifact.inline_text)
                target_slots = {f'{record.object_key}:{index}' for index in indices}

                def count_steps(steps):
                    return len({slots.get(step) for step in steps} & target_slots)

    if ordinary:
        if not covered_steps:
            return None
        return {'expected': len(covered_steps), 'covered': len(covered_steps), 'published': len(published_steps)}
    covered = expected if reused and expected == 1 else min(expected, count_steps(covered_steps))
    published = expected if reused and expected == 1 else min(covered, count_steps(published_steps))
    return {'expected': expected, 'covered': covered, 'published': published}


def execution_required(runtime, request, *, prepared=None, blocks=(), closing_text=False):
    from services.handlers.chat import content_tools
    # Explicit image submissions have their own completion ledger after
    # source closure. Legacy coupled actions and file/video evidence still
    # participate in the closure check.
    independent = closing_text and delivery_required(runtime, request, 'image')
    progress = None if independent else image_progress(runtime, request)
    if progress and progress['covered'] < progress['expected']:
        return {'stage': 'execute_required', 'next_tool': 'generate_image',
            'remaining_items': progress['expected'] - progress['covered'], 'covered_items': progress['covered'],
            'message': '稿件保存不代替本次实际出图。使用已保存版本和真实块引用完成尚未提交的条目；不重复已受理或结果未知的操作。'}
    if prepared is not None:
        for kind, label in content_tools.requested_deliveries(request, runtime).items():
            if content_tools.delivery_evidence(runtime, prepared, blocks, kind)[0] is None:
                return {'stage': 'execute_required', 'delivery_kind': kind,
                    'message': f'本轮要求的{label}尚未交付，已保存文字不能替代实际执行。'}
    return None


def image_effects(runtime, request):
    from .request_resolution import current_image_effects
    operations, reused = current_image_effects(runtime, request)
    return {'status': 'native_effect' if operations or reused else 'not_submitted',
        'effects': [{'operation_id': op.id, 'status': op.status,
                     **({'receipt_ref': op.receipt_ref} if op.receipt_ref else {})} for op in operations],
        'reused': reused}
