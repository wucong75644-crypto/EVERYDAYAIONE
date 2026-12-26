"""Organize a resolved saved selection into the existing native image calls.

This is a host scheduling step, not a model tool or another media ledger. The
normal executor still owns source proofs, policy, SQL acceptance and recovery.
"""
import copy
import json
import os

from .reducer import digest

KEY = '_saved_image_dispatch_v1'


async def prepare(runtime, request, prepared, *, server_image_plan=False):
    from services.handlers.chat import content_tools
    from . import content_objects as co
    from .completion import awaiting_user_input, delivery_blocked
    from .content_action import evaluate
    from .content_delivery import input_revision
    from .content_source import resolve
    from .pending_batch import pending_calls
    from .model_directed import enabled
    from .reference_boundary import NativeArguments, NativeToolCall
    from .request_resolution import binding, current_image_effects, unresolved

    # Restored native calls are handled by the pending batch reader.
    # A new chat selection is never a request to synthesize paid calls.
    if getattr(runtime, 'chat_input_facts', None):
        return []
    if (runtime is None or not enabled(runtime) or server_image_plan
            or os.getenv('CHAT_SAVED_IMAGE_DISPATCH_ENABLED', 'true').lower() not in {'true', '1', 'yes'}
            or not getattr(prepared, 'content_controls_available', False)
            or getattr(runtime, 'task_image_completion', None) is not None
            or runtime.cancellation_event.is_set()
            or content_tools.has_newer_image_input(runtime)):
        return []
    # Only the original saved-source contract is eligible. Inline creation,
    # previous-result edits and the ecommerce planner keep their own paths.
    offered = getattr(prepared, 'content_visible_tools', {}).get('generate_image') or {}
    if set(offered.get('parameters', {}).get('properties', {})) != {'content_source'}:
        return []
    if content_tools.uses_server_image_plan(prepared):
        return []
    selected = copy.deepcopy(binding(runtime) or {})
    target = selected.get('target') or {}
    revision = input_revision(runtime, request)
    if (selected.get('status') != 'resolved' or selected.get('input_revision') != revision
            or selected.get('execution_task_id') != str(runtime.task_id)
            or unresolved(runtime, request) or target.get('kind') != 'content'
            or len(target.get('item_indices', ())) < 2
            or content_tools.semantic_intent(request, runtime) not in {'execute_saved', 'generate'}
            or awaiting_user_input(runtime, request) or delivery_blocked(runtime)
            or pending_calls(prepared.messages)[0]):
        return []
    markers = (runtime.checkpoint_base.get(KEY) or {},
               (runtime.checkpoint_base.get('_task_followup_input_checkpoint') or {}).get(KEY) or {})
    if any(previous.get('owner') == str(runtime.task_id) and previous.get('input') == revision for previous in markers):
        return []  # A rejected item is not an invitation to retry a paid batch.
    frame = content_tools.semantic_context(request, runtime)
    if frame is None or frame.content_change not in (None, 'none'):
        return []
    view = evaluate(runtime, request)
    if (not view.completion or view.completion.get('stage') != 'execute_required'
            or view.revisions or any(item['stage'] != 'ready' for item in view.items)):
        return []

    first = {'artifact_id': target['artifact_id'], 'revision': target['revision'],
             'item_index': target['item_indices'][0]}
    try:
        source = await resolve(runtime, first, context=prepared.execution_context)
        artifact, record, _ = co._load_record(source.state, first)
        steps = {step.id: step for step in source.state.steps}
        if any(step.capability == 'platform.generate_image' and any(
                dependency in steps and steps[dependency].capability == 'platform.generate_image'
                for dependency in step.depends_on) for step in steps.values()):
            return []  # An explicit image dependency stays with the original scheduler.
        # Native operations remain authoritative when this input already has
        # partial receipts (including uncertain and failed operations).
        operations, _ = current_image_effects(runtime, request)
        handled = {op.step_id for op in operations}
        current = runtime.task_execution_state
        handled_slots = {b.media_slot for b in current.call_bindings if b.step_id in handled} if current else set()
        from .model_directed import content_item_identity
        handled_items = {content_item_identity(json.loads(a.inline_text).get('normalized', {}))
            for a in current.artifacts if a.step_id in handled and 'image.direct.recipe' in a.validations} if current else set()
        calls = []
        for index in target['item_indices']:
            if f'{record.object_key}:{index}' in handled_slots or (artifact.id, index) in handled_items:
                continue
            reference = {**first, 'item_index': index, 'sha256': artifact.sha256}
            bound, action = content_tools.bind_image_selection(runtime, request, source.state, reference)
            compiled, proof = co.compile_input(source.state, 'generate_image', action, bound,
                                               request_context=frame)
            # A changed material choice needs the existing explicit preparation;
            # a frozen saved selection must never guess replacement references.
            if frame.materials is not None:
                from .material_binding import execution_inputs, identity
                if [identity(ref) for ref in compiled['references']] != [
                        identity(ref) for ref in execution_inputs(tuple(frame.materials))]:
                    return []
            frozen = proof['reference']
            call_identity = digest([str(runtime.task_id), revision, artifact.id, record.revision, index, frozen])
            calls.append(NativeToolCall(name='generate_image', call_id='saved-image:' + call_identity,
                arguments=NativeArguments({'content_source': frozen})))
    except (ValueError, TypeError, PermissionError):
        # Missing blocks, a changed version or unresolved input must go through
        # the original read/clarification path, never an inferred replacement.
        return []
    if (not calls or runtime.cancellation_event.is_set()
            or revision != input_revision(runtime, request) or selected != binding(runtime)
            or awaiting_user_input(runtime, request) or delivery_blocked(runtime)):
        return []
    # The existing BEFORE_TOOL checkpoint persists this marker together with
    # the complete canonical assistant/tool-call list before business IO. A
    # crash uses pending_batch and the original invocation/operation receipts.
    runtime.checkpoint_base[KEY] = {'owner': str(runtime.task_id), 'input': revision,
        'call_ids': [call['id'] for call in calls]}
    from loguru import logger
    logger.info('saved_image_dispatch_prepared | task={} count={}', runtime.task_id, len(calls))
    return calls
