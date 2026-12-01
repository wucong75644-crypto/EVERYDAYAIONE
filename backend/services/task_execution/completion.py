"""Current-request obligations shared by text closure and model completion.

This derives mechanical facts only. Native ledgers still own dispatch, waiting,
authorization and the verification of physical results.
"""
from .reducer import digest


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


def execution_required(runtime, request, *, prepared=None, blocks=()):
    from services.handlers.chat import content_tools
    from .request_resolution import binding, current_image_effects
    from .request_window import action
    from .item_confirmation import directive
    intent = content_tools.semantic_intent(request, runtime)
    selected = binding(runtime)
    if intent in {'write_then_submit_images', 'execute_saved', 'generate', 'edit', 'repeat'} and selected:
        media = directive(request, runtime)
        target = selected.get('target') or {}
        indices = set(target.get('item_indices', ()))
        if media.wait_all:
            indices &= set(media.approved)
        elif media.wait_for:
            indices -= set(media.wait_for) - set(media.approved)
        frozen = action(runtime, request)
        expected = len(indices) if target.get('kind') == 'content' else (
            frozen.image_count if frozen and frozen.image_count else 1)
        if media.wait_all or media.wait_for:
            if target.get('kind') == 'content':
                expected = len(indices)
            elif media.wait_all:
                expected = len(media.approved)
            elif not (frozen and frozen.image_count):
                from .content_delivery import receipt
                authored = receipt(runtime, request)['saved_item_count']
                expected = len(set(range(1, authored + 1)) - set(media.wait_for) | set(media.approved))
        operations, reused = current_image_effects(runtime, request)
        steps = {op.step_id for op in operations if op.status != 'failed_before_dispatch'}
        state = getattr(runtime, 'task_execution_state', None)
        if state is not None:
            current_steps = {b.step_id for b in state.call_bindings if b.tool_name == 'generate_image'
                and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))}
            steps |= {a.step_id for a in state.artifacts if a.kind == 'image' and a.image_reuse is not None
                and a.step_id in current_steps and str(a.delivery_task_id) == selected['execution_task_id']}
        covered = len(steps)
        if state is not None and target.get('kind') == 'content' and indices:
            from .content_objects import objects, ContentRecord
            artifact = next((a for a in objects(state) if a.id == target.get('artifact_id')), None)
            slots = {b.media_slot for b in state.call_bindings if b.step_id in steps and b.media_slot}
            if artifact is not None and slots:
                record = ContentRecord.model_validate_json(artifact.inline_text)
                covered = len(slots & {f'{record.object_key}:{index}' for index in indices})
        if covered < expected and not (reused and expected == 1):
            return {'stage': 'execute_required', 'next_tool': 'generate_image',
                'remaining_items': expected - covered,
                'message': '稿件保存不代替本次实际出图。使用已保存版本和真实块引用完成尚未提交的条目；不重复已受理或结果未知的操作。'}
    if prepared is not None:
        for tool, label in content_tools.requested_delivery_tools(request, runtime).items():
            if content_tools.delivery_status(runtime, prepared, blocks, tool) is None:
                return {'stage': 'execute_required', 'next_tool': tool,
                    'message': f'本轮要求的{label}尚未交付，已保存文字不能替代实际执行。'}
    return None


def image_effects(runtime, request):
    from .request_resolution import current_image_effects
    operations, reused = current_image_effects(runtime, request)
    return {'status': 'native_effect' if operations or reused else 'not_submitted',
        'effects': [{'operation_id': op.id, 'status': op.status,
                     **({'receipt_ref': op.receipt_ref} if op.receipt_ref else {})} for op in operations],
        'reused': reused}
