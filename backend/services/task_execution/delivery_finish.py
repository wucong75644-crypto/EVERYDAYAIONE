"""Close an existing text delivery; never create content or dispatch effects."""
import copy
import json

from services.conversation_commands import SafePoint
from services.tools.model_contracts import offered_argument_error
from . import content_delivery as delivery
from .contracts import TaskError
from .reducer import digest

PURPOSE = 'finish_delivery'


def is_call(call):
    try:
        return call['name'] == 'respond_without_execution' and json.loads(call['arguments']).get('purpose') == PURPOSE
    except (ValueError, TypeError, AttributeError):
        return False


async def execute(*, runtime, request, prepared, handler, calls, blocks, sink, turn,
                  next_model_round, build_checkpoint, assistant_message, recovery_only=False,
                  assistant_already_present=False, repeated_tool_call_guard=None):
    from services.handlers.chat import content_tools
    from .request_resolution import RESPONSE_SCHEMA
    from .content_action import evaluate
    from .completion import execution_required, delivery_blocked
    from .model_bridge import commit_projection
    from .reference_boundary import for_runtime

    before = copy.deepcopy(runtime.checkpoint_base.get(delivery.KEY))
    old_messages, old_blocks = copy.deepcopy(prepared.messages), copy.deepcopy(blocks)
    sequence = runtime.replay_save_sequence
    if not assistant_already_present:
        prepared.messages.append(assistant_message)
    updates = []
    committing = False
    stopped = False
    notice = None
    try:
        for call in calls:
            try:
                if len(calls) != 1 or not is_call(call):
                    raise TaskError('CONTENT_DELIVERY_SINGLE_CALL_REQUIRED')
                if not content_tools.enabled(runtime, prepared.execution_context):
                    raise TaskError('CONTENT_DELIVERY_SCOPE_DENIED')
                args = json.loads(call['arguments'])
                if offered_argument_error(call['name'], args, RESPONSE_SCHEMA['function']['parameters']):
                    raise TaskError('CONTENT_DELIVERY_ARGUMENTS_INVALID')
                from .content_source import _check_identity
                _check_identity(runtime.task_execution_state, prepared.execution_context)
                journal = delivery.current(runtime, request)
                sources = sorted(args['content_sources'], key=lambda row: (row['artifact_id'], row['revision']))
                signature = digest(sources)
                previous = journal.get('closure') or {}
                if recovery_only and (previous.get('version') != 1 or previous.get('call_id') != call['id']
                        or previous.get('arguments_sha256') != digest(args)):
                    raise TaskError('CONTENT_DELIVERY_RECOVERY_UNVERIFIED')
                batches = delivery.saved_batches(runtime, request)
                expected = sorted([{'artifact_id': row['artifact_id'], 'revision': row['revision']}
                    for row in batches], key=lambda row: (row['artifact_id'], row['revision']))
                if not expected or sources != expected:
                    raise TaskError('CONTENT_DELIVERY_SOURCES_CHANGED')
                if previous.get('phase') == 'committed' and previous.get('sources_sha256') == signature:
                    result = previous['result']
                else:
                    if runtime.task_execution_state.status != 'active' or delivery_blocked(runtime):
                        raise TaskError('CONTENT_DELIVERY_INPUT_REVIEW_REQUIRED')
                    if not delivery.is_open(runtime, request):
                        raise TaskError('CONTENT_DELIVERY_NOT_OPEN')
                    pending = evaluate(runtime, request, include_delivery=False).completion
                    pending = pending or execution_required(runtime, request, prepared=prepared, blocks=blocks)
                    if pending:
                        raise TaskError('CONTENT_DELIVERY_ACTION_REQUIRED')
                    proposal = {'version': 1, 'phase': 'proposed', 'call_id': call['id'],
                        'owner_task_id': str(runtime.task_id), 'input_revision': delivery.input_revision(runtime, request),
                        'arguments_sha256': digest(args), 'sources_sha256': signature,
                        'sources': copy.deepcopy(expected), 'evidence_sha256': digest(batches)}
                    if recovery_only and previous != proposal:
                        raise TaskError('CONTENT_DELIVERY_RECOVERY_UNVERIFIED')
                    runtime.checkpoint_base[delivery.KEY] = delivery.checked_size({**journal, 'closure': proposal})
                    if not recovery_only:
                        committing = True
                        await commit_projection(runtime=runtime, candidate=runtime.task_execution_state,
                            prepared=prepared, blocks=blocks, point=SafePoint.BEFORE_TOOL,
                            build_checkpoint=build_checkpoint, turn=turn, next_model_round=next_model_round,
                            repeated_tool_call_guard=repeated_tool_call_guard)
                        committing = False
                        before = copy.deepcopy(runtime.checkpoint_base[delivery.KEY])
                        old_messages, old_blocks = copy.deepcopy(prepared.messages), copy.deepcopy(blocks)
                        sequence = runtime.replay_save_sequence
                    runtime.checkpoint_base[delivery.KEY] = {**journal, 'delivery_complete': True}
                    result = {'ok': True, 'delivery': delivery.receipt(runtime, request)}
                    runtime.checkpoint_base[delivery.KEY]['closure'] = {**proposal, 'phase': 'committed', 'result': result}
                for block in blocks:
                    if block.get('content_artifact_id') in {row['artifact_id'] for row in batches}:
                        block['content_delivery_final'] = True
                        updates.append(block)
                handler._content_delivery_closed = True
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                if committing:
                    raise
                code = str(error) if isinstance(error, TaskError) else 'CONTENT_DELIVERY_ARGUMENTS_INVALID'
                result = {'ok': False, 'code': code,
                    'message': '本次收尾未通过核验，已保存稿件保留。核对本轮全部saved_sources及版本；仍欠实际执行时继续原工具，不重新保存正文。'}
                if code not in {'CONTENT_DELIVERY_SCOPE_DENIED', 'CONTENT_SOURCE_SCOPE_DENIED'}:
                    result['delivery'] = delivery.receipt(runtime, request)
                if code == 'CONTENT_DELIVERY_ACTION_REQUIRED':
                    result['pending_action'] = pending
                from services.handlers.chat.tool_argument_repairs import control_failure
                result = control_failure(runtime, request, call, result)
                if result['stopped']:
                    stopped = True
            prepared.messages.append({'role': 'tool', 'tool_call_id': call['id'],
                'content': json.dumps(for_runtime(runtime).value(result), ensure_ascii=False)})
        blocks[:] = [b for b in blocks if b.get('tool_call_id') not in {c['id'] for c in calls}]
        if delivery.KEY in runtime.checkpoint_base:
            delivery.checked_size(runtime.checkpoint_base[delivery.KEY])
        candidate = runtime.task_execution_state
        if stopped:
            notice = {'type': 'text', 'text': '收尾多次校验未通过，已保存稿件保留，本轮交付尚未关闭。',
                      'content_incomplete': True, 'task_status': 'partial'}
            blocks.append(notice)
            if candidate is not None and candidate.status == 'active':
                candidate = candidate.model_copy(update={'status': 'partial', 'revision': candidate.revision + 1})
        await commit_projection(runtime=runtime, candidate=candidate,
            prepared=prepared, blocks=blocks, point=SafePoint.AFTER_TOOL, build_checkpoint=build_checkpoint,
            turn=turn, next_model_round=next_model_round, repeated_tool_call_guard=repeated_tool_call_guard)
    except BaseException:
        # Retain a confirmed proposal, but never retain an unconfirmed close.
        if runtime.replay_save_sequence == sequence:
            if before is None:
                runtime.checkpoint_base.pop(delivery.KEY, None)
            else:
                runtime.checkpoint_base[delivery.KEY] = before
            prepared.messages[:] = old_messages
            blocks[:] = old_blocks
            handler._content_delivery_closed = False
        raise
    for block in updates:
        await sink.on_block_update(block)
    if notice is not None:
        handler._content_delivery_close_stopped = True
        await sink.on_block(notice)
    from services.agent.observability.chat_lifecycle import completion_decision
    completion_decision(runtime, request, status=delivery.receipt(runtime, request)['state'],
        reason='delivery_closed' if getattr(handler, '_content_delivery_closed', False) else 'delivery_close_rejected')
