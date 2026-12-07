"""Model-facing batch envelope over the existing, individually fenced image calls.

Only immutable saved selections are batched. Native policy, invocation receipts,
SQL budgets, worker submission, retry and result delivery remain authoritative.
"""
from __future__ import annotations

import copy
import json

from .contracts import TaskError
from .reducer import digest

NAME = 'generate_images'
KEY = '_saved_image_batch_v1'


def selected(runtime, request):
    from services.handlers.chat import content_tools
    frame = content_tools.semantic_context(request, runtime)
    target = getattr(frame, 'target', None)
    if (content_tools.semantic_intent(request, runtime) not in {'generate', 'execute_saved', 'write_then_submit_images'}
            or target is None or target.kind != 'content' or len(target.item_indices) < 2
            or getattr(runtime, 'task_image_completion', None) is not None
            or content_tools.has_newer_image_input(runtime)):
        return None
    return target


def offer(runtime, request, prepared, tools):
    from core.config import get_settings
    settings = get_settings()
    if (runtime is None or not settings.chat_image_batch_enabled
            or not getattr(prepared, 'content_controls_available', False)
            or selected(runtime, request) is None):
        return tools
    single = next((t for t in tools if t['function']['name'] == 'generate_image'), None)
    if single is None:
        return tools
    parameters = single['function']['parameters']
    source = parameters.get('properties', {}).get('content_source')
    # Inline drafts, edits and server-owned ecommerce plans keep their own path.
    if source is None or set(parameters.get('properties', {})) != {'content_source'}:
        return tools
    prepared.batch_image_single_tool = copy.deepcopy(single)
    batch = {'type': 'function', 'function': {'name': NAME,
        'description': ('一次提交本轮已明确选中的全部独立保存方案。按用户选中顺序列出每项content_source，'
            '不能扩大为全部目录、跳过选中项、混入未保存草稿或依赖尚未生成底图的编辑。'
            '服务端逐项使用原单图校验、任务和积分账本；受理后图片异步完成。'
            '本轮多项选择用此工具一次提交，不逐张反复调用模型。只处理当前批量，不与其他工具混用。'),
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['items'],
            **({'$defs': copy.deepcopy(parameters['$defs'])} if '$defs' in parameters else {}),
            'properties': {'items': {'type': 'array', 'minItems': 2,
                'maxItems': settings.chat_image_max_requests,
                'items': {'type': 'object', 'additionalProperties': False,
                    'required': ['content_source'], 'properties': {'content_source': copy.deepcopy(source)}}}}}}}
    return [batch if t is single else t for t in tools]


class BatchMessages(list):
    """Keep provider transcript valid while native subcalls checkpoint normally."""
    def __init__(self, native, outer, record):
        super().__init__(native)
        self.outer, self.record = outer, record


def checkpoint(messages, payload):
    if isinstance(messages, BatchMessages):
        payload[KEY] = {**messages.record, 'native_messages': payload['messages']}
        payload['messages'] = copy.deepcopy(messages.outer)
        payload['tool_call_ids'] = [messages.record['call']['id']]
    return payload


def read(runtime):
    record = runtime.checkpoint_base.get(KEY)
    if record is None:
        return None
    if not isinstance(record, dict):
        raise TaskError('IMAGE_BATCH_CHECKPOINT_INVALID')
    if record.get('owner') != str(runtime.task_id) or record.get('turn') != str(runtime.turn_id):
        if record.get('result') is not None:
            return None  # Completed historical batches grant no authority to this turn.
        raise TaskError('IMAGE_BATCH_OWNER_CHANGED')
    if record.get('version') != 1:
        raise TaskError('IMAGE_BATCH_CHECKPOINT_INVALID')
    immutable = {k: record[k] for k in ('owner', 'turn', 'input', 'call', 'native_calls', 'errors', 'estimated_credits', 'single_tool')}
    if record.get('sha256') != digest(immutable):
        raise TaskError('IMAGE_BATCH_CHECKPOINT_CHANGED')
    return record


async def prepare(runtime, request, prepared, call):
    from core.config import get_settings
    from services.handlers.chat import content_tools
    from services.tools.argument_validation import decode_tool_arguments, _issues
    from .reference_boundary import for_runtime
    from . import content_objects as co
    from .content_source import resolve
    from .content_delivery import input_revision
    from services.handlers.chat_image_request import validate_single_image_request

    if not get_settings().chat_image_batch_enabled or not content_tools.enabled(runtime, prepared.execution_context):
        raise TaskError('IMAGE_BATCH_NOT_OFFERED')
    target = selected(runtime, request)
    if target is None:
        raise TaskError('IMAGE_BATCH_SELECTION_REQUIRED')
    offered = getattr(prepared, 'content_visible_tools', {}).get(NAME)
    if offered is None:
        raise TaskError('IMAGE_BATCH_NOT_OFFERED')
    raw = decode_tool_arguments(call['arguments'])
    model_schema = for_runtime(runtime).schema({'function': offered})['function']['parameters']
    if _issues(raw, model_schema, image_hints=False):
        raise TaskError('IMAGE_BATCH_ARGUMENTS_INVALID')
    args = for_runtime(runtime).arguments(raw, tool=NAME)
    if len(args['items']) != len(target.item_indices):
        raise TaskError('IMAGE_BATCH_SELECTION_CHANGED')
    settings = get_settings()
    native, errors, indices, costs = [], [], [], []
    for position, entry in enumerate(args['items']):
        reference = co.ImageContentReference.model_validate(entry['content_source'])
        if reference.artifact_id != target.artifact_id or reference.revision not in (None, target.revision):
            raise TaskError('IMAGE_BATCH_SOURCE_CHANGED')
        source = await resolve(runtime, reference.model_dump(mode='json', exclude_none=True), context=prepared.execution_context)
        artifact, record, _ = co._load_record(source.state, reference)
        if record.revision != target.revision:
            raise TaskError('CONTENT_BASE_VERSION_CHANGED')
        bound, action = content_tools.bind_image_selection(runtime, request, source.state,
            reference.model_dump(mode='json', exclude_none=True))
        compiled, proof = co.compile_input(source.state, 'generate_image', action, bound,
            request_context=content_tools.semantic_context(request, runtime))
        frozen = proof['reference']
        index = frozen['item_index']
        indices.append(index)
        # The reference checksum freezes body, options, materials and block order.
        frozen = {**frozen, 'revision': record.revision,
                  **({'regenerate': reference.regenerate} if reference.regenerate else {})}
        child_id = 'image-batch:' + digest([str(runtime.task_id), str(runtime.turn_id),
            input_revision(runtime, request), position, frozen])
        try:
            price_input = {k: v for k, v in compiled.items() if k not in {'source_prompt', 'size_requirement'}}
            cost = validate_single_image_request(price_input, len(compiled.get('references', [])))['estimated_credits']
        except (ValueError, TypeError) as error:
            errors.append({'item_index': index, 'status': 'not_accepted', 'code': str(error)})
            continue
        costs.append(cost)
        native.append({'id': child_id, 'name': 'generate_image',
            'arguments': json.dumps({'content_source': frozen}, ensure_ascii=False)})
    if indices != list(target.item_indices) or len(indices) != len(set(indices)):
        raise TaskError('IMAGE_BATCH_SELECTION_CHANGED')
    if len(indices) > settings.chat_image_max_requests or sum(costs) > settings.chat_image_max_credits:
        raise TaskError('IMAGE_BATCH_BUDGET_EXCEEDED')
    record = {'version': 1, 'owner': str(runtime.task_id), 'turn': str(runtime.turn_id),
        'input': input_revision(runtime, request), 'call': {k: call[k] for k in ('id', 'name', 'arguments')},
        'native_calls': native, 'errors': errors, 'estimated_credits': sum(costs),
        'single_tool': copy.deepcopy(prepared.batch_image_single_tool)}
    record['sha256'] = digest({k: record[k] for k in ('owner', 'turn', 'input', 'call', 'native_calls', 'errors', 'estimated_credits', 'single_tool')})
    return record


async def execute(*, handler, request, prepared, runtime, calls, blocks, sink, turn, turn_text,
                  cancellation_event, next_model_round, totals, execute_native, build_checkpoint,
                  assistant_message, recovery_only=False):
    from services.conversation_commands import SafePoint
    from services.conversation_state import ConversationStopRequested
    from .reference_boundary import NativeArguments, NativeToolCall
    from .pending_batch import pending_calls

    def outer_assistant(text, entries):
        message = assistant_message(text, entries)
        if getattr(prepared, 'last_provider_output', None):
            message['_dashscope_output'] = prepared.last_provider_output
        if getattr(prepared, 'last_reasoning_content', ''):
            message['reasoning_content'] = prepared.last_reasoning_content
        return message

    async def save():
        await runtime.safe_point(SafePoint.BEFORE_TOOL, replay_payload=build_checkpoint(
            prepared.messages, blocks, turn, next_model_round=next_model_round))

    if runtime is None:
        raise TaskError('IMAGE_BATCH_ACTOR_REQUIRED')
    record = read(runtime)
    existing = record and len(calls) == 1 and record['call']['id'] == calls[0]['id']
    if existing and record['call'] != {k: calls[0][k] for k in ('id', 'name', 'arguments')}:
        raise TaskError('IMAGE_BATCH_CALL_CHANGED')
    if record and not existing and record.get('result') is None:
        raise ConversationStopRequested('image_batch_pending')
    if existing:
        from .content_delivery import input_revision
        if record['input'] != input_revision(runtime, request):
            raise ConversationStopRequested('image_batch_input_changed')
    def restore_receipt_state(saved):
        from .image_binding import image_dependencies_waiting
        prepared.image_receipt_seen = bool(saved.get('all_accepted', False))
        handler._terminal_image_pending = bool(runtime.task_execution_state is not None
            and image_dependencies_waiting(runtime.task_execution_state))

    if not existing:
        try:
            if len(calls) != 1 or calls[0]['name'] != NAME or recovery_only:
                raise TaskError('IMAGE_BATCH_SINGLE_CALL_REQUIRED')
            candidate = await prepare(runtime, request, prepared, calls[0])
            if (record and record.get('result') is not None and record['input'] == candidate['input']
                    and record['native_calls'] == candidate['native_calls']):
                restore_receipt_state(record)
                prepared.messages.append(outer_assistant(turn_text, calls))
                prepared.messages.append({'role': 'tool', 'tool_call_id': calls[0]['id'], 'content': record['result']})
                await save()
                return None
            record = candidate
            await check_budget(handler, request, record, check_limits=False)
        except (ValueError, TypeError, PermissionError) as error:
            # No business IO happened. Return one matched result for every call.
            prepared.messages.append(outer_assistant(turn_text, calls))
            for call in calls:
                prepared.messages.append({'role': 'tool', 'tool_call_id': call['id'],
                    'content': json.dumps({'ok': False, 'accepted': False, 'code': str(error),
                        'message': '本批未执行。多项独立保存方案用generate_images一次提交，核对全部选中项、版本和预算；单图或依赖编辑保留原入口。'}, ensure_ascii=False)})
            attempt_key = '_image_batch_rejections_v1'
            attempts = runtime.checkpoint_base.get(attempt_key, {})
            from .content_delivery import input_revision
            identity = input_revision(runtime, request)
            count = attempts.get('count', 0) + 1 if attempts.get('input') == identity else 1
            runtime.checkpoint_base[attempt_key] = {'input': identity, 'count': count}
            if count >= 2:
                handler._tool_result_stop_reason = '批量图片请求未通过核验，已停止提交，请核对所选方案。'
            await save()
            return None
        prepared.messages.append(outer_assistant(turn_text, calls))
        runtime.checkpoint_base[KEY] = record
        from loguru import logger
        logger.info('saved_image_batch_prepared | task={} count={} estimated_credits={}', runtime.task_id, len(record['native_calls']), record['estimated_credits'])
        await save()  # Full stable child identity list before any paid effect.
    elif record.get('result') is not None:
        restore_receipt_state(record)
        # A repeated envelope recovers its result, never starts another batch.
        if not any(m.get('tool_call_id') == calls[0]['id'] for m in prepared.messages):
            prepared.messages.append({'role': 'tool', 'tool_call_id': calls[0]['id'], 'content': record['result']})
        return None
    outer = prepared.messages
    native_messages = record.get('native_messages')
    if native_messages is None:
        native_messages = copy.deepcopy(outer[:-1])
        child_calls = [NativeToolCall(name='generate_image', call_id=c['id'],
            arguments=NativeArguments(json.loads(c['arguments']))) for c in record['native_calls']]
        already = False
    else:
        child_calls, _ = pending_calls(native_messages)
        allowed = {c['id'] for c in record['native_calls']}
        if any(c['id'] not in allowed or c['name'] != 'generate_image' for c in child_calls):
            raise TaskError('IMAGE_BATCH_RECOVERY_CALL_CHANGED')
        already = True
    inner = copy.copy(prepared)
    inner.messages = BatchMessages(copy.deepcopy(native_messages), outer, record)
    inner.last_provider_output = None
    inner.last_reasoning_content = ''
    single = record['single_tool']
    inner.content_controls_available = True
    if single:
        inner.content_visible_tools = {**getattr(prepared, 'content_visible_tools', {}), 'generate_image': single['function']}
    if cancellation_event.is_set():
        raise ConversationStopRequested('image_batch_cancelled')
    if child_calls:
        await execute_native(handler=handler, request=request, prepared=inner, runtime=runtime,
            calls=list(child_calls), blocks=blocks, sink=sink, totals=totals, turn=turn,
            turn_text='', next_model_round=next_model_round, previewed_call_ids=set(),
            cancellation_event=cancellation_event, assistant_already_present=already,
            recovery_only=already)
    if pending_calls(inner.messages)[0]:
        raise ConversationStopRequested('image_batch_native_reconciliation_required')
    outputs = {m['tool_call_id']: m['content'] for m in inner.messages if m.get('role') == 'tool'}
    missing = [c['id'] for c in record['native_calls'] if c['id'] not in outputs]
    if missing:
        raise ConversationStopRequested('image_batch_native_receipt_missing')
    result = json.dumps({'status': 'processed', 'completed': False,
        'items': [{'item_index': json.loads(c['arguments'])['content_source']['item_index'],
                   'call_id': c['id'], 'result': outputs[c['id']]} for c in record['native_calls']],
        'not_accepted': record['errors'],
        'message': '逐项受理结果以上述原生回执为准，图片通过各自任务异步交付。'}, ensure_ascii=False)
    prepared.image_receipt_seen = bool(getattr(inner, 'image_receipt_seen', False) and not record['errors'])
    runtime.checkpoint_base[KEY] = {**{k: v for k, v in record.items() if k != 'native_messages'}, 'result': result, 'all_accepted': prepared.image_receipt_seen}
    prepared.messages.append({'role': 'tool', 'tool_call_id': record['call']['id'], 'content': result})
    for block in blocks:
        if block.get('tool_call_id') == record['call']['id']:
            block.update(status='completed', output=result)
            await sink.on_block_update(block)
    from loguru import logger
    logger.info('saved_image_batch_processed | task={} count={} rejected={}', runtime.task_id, len(record['native_calls']), len(record['errors']))
    await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload=build_checkpoint(
        prepared.messages, blocks, turn, next_model_round=next_model_round))
    return None


async def check_budget(handler, request, record, *, check_limits=True):
    """Known insufficiency stops before new effects; native SQL still fences races."""
    import asyncio
    from core.config import get_settings
    settings = get_settings()
    parent = await asyncio.to_thread(lambda: handler.db.table('tasks').select(
        'id,user_id,org_id,conversation_id,request_params').eq('id',request.task_id).single().execute().data)
    if (not isinstance(parent, dict) or parent.get('user_id') != request.user_id
            or parent.get('org_id') != handler.org_id or parent.get('conversation_id') != request.conversation_id):
        raise TaskError('IMAGE_BATCH_PARENT_DENIED')
    if not check_limits:
        return
    params = parent.get('request_params') or {}
    budget = params.get('_media_budget_v1') or {}
    retries = params.get('_media_retry_budget_v1') or {}
    if (budget.get('requests', 0) + len(record['native_calls']) > min(settings.chat_image_max_requests, budget.get('max_requests', settings.chat_image_max_requests))
            or budget.get('reserved_credits', 0) + retries.get('reserved_credits', 0) + record['estimated_credits']
            > min(settings.chat_image_max_credits, budget.get('max_credits', settings.chat_image_max_credits))):
        raise TaskError('IMAGE_BATCH_BUDGET_EXCEEDED')


async def native_budget_error(runtime, handler, request, calls):
    """Price the already verified native recipes, including inherited canvas specs.

    Reused receipts are absent from calls. No new effect has begun at this gate.
    The original SQL reservation still owns correctness under concurrent changes.
    """
    from services.handlers.chat_image_request import validate_single_image_request
    try:
        total = 0
        for call in calls:
            artifact = next((a for a in runtime.task_execution_state.artifacts
                if a.source_call_id == call['id'] and 'image.direct.recipe' in a.validations), None)
            if artifact is None:
                raise TaskError('IMAGE_BATCH_PRICE_UNAVAILABLE')
            recipe = json.loads(artifact.inline_text)
            total += validate_single_image_request(recipe['normalized'], len(recipe['resolved']))['estimated_credits']
        await check_budget(handler, request, {'native_calls': calls, 'estimated_credits': total})
    except (ValueError, TypeError, PermissionError) as error:
        return '本批尚未提交：' + str(error) + '。请核对当前预算与方案规格。'
    return None
