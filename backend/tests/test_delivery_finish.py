"""Exercise save, public selectors, quiet closure and Actor recovery together."""
import copy
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from services.conversation_commands import SafePoint
from services.handlers.chat.execution_engine import _execute_tools, _build_replay_context, _RepeatedToolCallGuard
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution import content_objects as co, content_delivery as delivery, request_resolution as rr
from services.task_execution.content_completion import phase
from services.task_execution.direct_loop import schemas
from services.task_execution.pending_batch import recover_pending_batch
from services.task_execution.reference_boundary import for_runtime
from services.task_execution.text_delivery import check
from tests.test_model_directed_loop import case, execute
from tests.model_update_fixtures import call
from tests.semantic_fixtures import semantic_request
from tests.test_content_objects import run_content_loop


async def open_case(callback=None, *, context=True, document=None):
    r, p, h, q = case(callback)
    p.content_controls_available = True
    if context:
        target = {'kind': 'current', 'basis': 'current_input'}
        r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(uuid4()), 'requests': [], 'image_reference_version': 1}
        q = semantic_request(q, 'write', target=target)
        rr.freeze(r, q, target)
    body = {'document': document} if document else {'text': '# 原稿\n\n保留结构和产品真实比例。'}
    blocks = await execute(r, p, h, q, [call(co.SAVE, {**body,
        'delivery_complete': False}, 'write')])
    return r, p, h, q, blocks


def finish_call(r, q, key='finish', sources=None):
    args = {'purpose': 'finish_delivery', 'content_sources': sources or delivery.receipt(r, q)['saved_sources']}
    return call(rr.RESPOND, for_runtime(r).value(args), key)


@pytest.mark.asyncio
@pytest.mark.parametrize('context', [False, True])
async def test_saved_open_receipt_and_public_schema_close_without_new_content(context):
    r, p, h, q, blocks = await open_case(context=context)
    saved = copy.deepcopy(r.task_execution_state)
    assert phase(r, q)['stage'] == 'delivery_open'
    feedback = check(r, q, {'purpose': 'explanation'})
    assert 'ok' not in feedback and 'expected_items' not in feedback
    assert feedback['delivery']['saved_item_count'] == 1
    assert '尚未完整保存' not in feedback['message']
    schema = for_runtime(r).schema(schemas(r))
    offered = next(t['function']['parameters'] for t in schema if t['function']['name'] == rr.RESPOND)
    c = finish_call(r, q)
    p.last_reasoning_content = '已有稿件已完成，核验引用后结束。'
    Draft202012Validator(offered).validate(json.loads(c['arguments']))
    for example in offered.get('examples', []):
        Draft202012Validator(offered).validate(example)
        assert 'text' not in example and example['content_sources']
    await execute(r, p, h, q, [c], blocks)
    assert r.task_execution_state == saved
    assert delivery.receipt(r, q)['state'] == 'complete'
    assert len(blocks) == 1 and blocks[0]['text'].startswith('# 原稿')
    assert blocks[0]['content_delivery_final']
    assert json.loads(p.messages[-1]['content'])['delivery']['state'] == 'complete'
    assert p.messages[-2]['reasoning_content'] == p.last_reasoning_content
    assert '_request_response_v1' not in r.checkpoint_base
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_batches_are_all_required_and_rejections_do_not_recreate_content():
    r, p, h, q, blocks = await open_case()
    first = delivery.receipt(r, q)['saved_sources']
    await execute(r, p, h, q, [call(co.SAVE, {'text': '第二份独立方案', 'delivery_complete': False}, 'second')], blocks)
    assert len(delivery.saved_batches(r, q)) == 2
    before = copy.deepcopy(r.task_execution_state)
    await execute(r, p, h, q, [finish_call(r, q, sources=first)], blocks)
    assert not json.loads(p.messages[-1]['content'])['ok']
    assert delivery.is_open(r, q) and r.task_execution_state == before
    await execute(r, p, h, q, [finish_call(r, q, key='all')], blocks)
    assert delivery.receipt(r, q)['state'] == 'complete'
    assert r.task_execution_state == before and len(blocks) == 2


@pytest.mark.asyncio
async def test_new_input_cannot_close_previous_saved_text():
    r, p, h, q, blocks = await open_case()
    c = finish_call(r, q)
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = str(uuid4())
    await execute(r, p, h, q, [c], blocks)
    assert not json.loads(p.messages[-1]['content'])['ok']
    assert len(co.objects(r.task_execution_state)) == 1


@pytest.mark.asyncio
async def test_finish_does_not_bypass_requested_image_execution():
    r, p, h, q, blocks = await open_case()
    q = semantic_request(q, 'write_then_submit_images', target={'kind': 'current', 'basis': 'current_input'})
    rr.freeze(r, q, q.params['_ecom_workflow']['request_context']['target'])
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_DELIVERY_ACTION_REQUIRED'
    assert result['pending_action']['next_tool'] == 'generate_image'
    assert delivery.is_open(r, q) and not r.task_execution_state.operations


@pytest.mark.asyncio
async def test_finish_replay_is_idempotent_even_when_it_is_no_longer_offered():
    r, p, h, q, blocks = await open_case()
    c = finish_call(r, q)
    await execute(r, p, h, q, [c], blocks)
    before = copy.deepcopy(r.task_execution_state)
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, calls=[c], blocks=blocks,
        turn=0, turn_text='', next_model_round=1, previewed_call_ids=set(),
        cancellation_event=r.cancellation_event, sink=CollectingExecutionSink(), recovery_only=True)
    assert json.loads(p.messages[-1]['content'])['ok']
    assert r.task_execution_state == before and len(blocks) == 1


@pytest.mark.asyncio
async def test_checkpoint_failure_keeps_proposal_for_pending_batch_recovery():
    snapshots = []
    fail_close = False
    async def checkpoint(point, payload):
        if fail_close and point == SafePoint.AFTER_TOOL:
            raise RuntimeError('close reply lost before commit')
        snapshots.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}
    r, p, h, q, blocks = await open_case(checkpoint)
    c = finish_call(r, q)
    fail_close = True
    with pytest.raises(RuntimeError):
        await execute(r, p, h, q, [c], blocks)
    assert delivery.is_open(r, q)
    assert r.checkpoint_base[delivery.KEY]['closure']['phase'] == 'proposed'
    assert snapshots[-1][delivery.KEY]['closure']['phase'] == 'proposed'
    assert p.messages[-1]['role'] == 'assistant'
    fail_close = False
    await recover_pending_batch(prepared=p, runtime=r, request=q, handler=h,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=blocks,
        cancellation_event=r.cancellation_event, model_round=1,
        execute_tools=_execute_tools, repeated_tool_call_guard=_RepeatedToolCallGuard())
    assert delivery.receipt(r, q)['state'] == 'complete'
    assert p.messages[-1]['role'] == 'tool' and json.loads(p.messages[-1]['content'])['ok']
    assert len(co.objects(r.task_execution_state)) == 1


@pytest.mark.asyncio
async def test_unrecorded_recovery_cannot_invent_a_successful_close():
    r, p, h, q, blocks = await open_case()
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, calls=[finish_call(r, q)], blocks=blocks,
        turn=0, turn_text='', next_model_round=1, previewed_call_ids=set(),
        cancellation_event=r.cancellation_event, sink=CollectingExecutionSink(), recovery_only=True)
    assert json.loads(p.messages[-1]['content'])['code'] == 'CONTENT_DELIVERY_RECOVERY_UNVERIFIED'
    assert delivery.is_open(r, q)


@pytest.mark.asyncio
async def test_execution_loop_finishes_open_delivery_without_repeating_body():
    from services.adapters.types import StreamChunk, ToolCallDelta
    r, p, h, q, blocks = await open_case()
    c = finish_call(r, q)
    rounds = []
    async def stream(**kwargs):
        rounds.append(kwargs)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=c['id'], name=c['name'], arguments_delta=c['arguments'])])
    _, result, _ = await run_content_loop(r, p, h, q, stream, blocks=blocks)
    assert len(rounds) == 1
    assert len(co.objects(r.task_execution_state)) == 1
    assert r.task_execution_state.status == 'completed'
    assert not any('未提交新的图片任务' in b.get('text', '') for b in result)


@pytest.mark.asyncio
async def test_original_repeat_trajectory_uses_state_feedback_then_quiet_finish():
    from services.adapters.types import StreamChunk, ToolCallDelta
    r, p, h, q, _ = await open_case()
    rounds = []
    async def stream(**kwargs):
        rounds.append(kwargs)
        if len(rounds) == 1:
            yield StreamChunk(content='已经完成，下面重新给你完整正文：不要显示这份重复正文。', finish_reason='stop')
        else:
            c = finish_call(r, q)
            feedback = next(message['content'] for message in reversed(p.messages)
                if message.get('role') == 'system' and message.get('content', '').startswith('[Current content action correction]'))
            assert 'delivery_open' in feedback and 'CONTENT_TEXT_DELIVERY_REQUIRED' not in feedback
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=c['id'], name=c['name'], arguments_delta=c['arguments'])])
    sink, result, totals = await run_content_loop(r, p, h, q, stream)
    assert len(rounds) == 2
    assert '不要显示' not in sink.text + totals.text
    assert len(co.objects(r.task_execution_state)) == 1
    assert delivery.receipt(r, q)['state'] == 'complete'


@pytest.mark.asyncio
async def test_close_errors_share_original_argument_repair_budget():
    from services.handlers.chat import tool_argument_repairs as repairs
    r, p, h, q, blocks = await open_case()
    for index in range(3):
        c = finish_call(r, q, key=f'invalid-{index}')
        args = json.loads(c['arguments'])
        args['text'] = '不能借收尾重新写正文'
        c['arguments'] = json.dumps(args, ensure_ascii=False)
        await execute(r, p, h, q, [c], blocks)
    assert repairs.stopped(r, q)
    assert json.loads(p.messages[-1]['content'])['stopped']
    assert len(co.objects(r.task_execution_state)) == 1 and delivery.is_open(r, q)
    assert '_request_response_v1' not in r.checkpoint_base
    assert r.task_execution_state.status == 'partial'
    assert blocks[-1]['content_incomplete']


@pytest.mark.asyncio
async def test_failed_later_save_preserves_open_batches_and_cannot_close_them():
    r, p, h, q, blocks = await open_case()
    prior = copy.deepcopy(delivery.saved_batches(r, q))
    await execute(r, p, h, q, [call(co.SAVE, {'text': '', 'delivery_complete': True}, 'invalid-save')], blocks)
    assert delivery.is_open(r, q)
    assert delivery.saved_batches(r, q) == prior


@pytest.mark.asyncio
async def test_old_multi_batch_journal_is_not_guessed_into_a_complete_single_batch():
    r, p, h, q, blocks = await open_case()
    await execute(r, p, h, q, [call(co.SAVE, {'text': '另一份', 'delivery_complete': False}, 'second')], blocks)
    r.checkpoint_base[delivery.KEY].pop('saved_batches')
    r.checkpoint_base[delivery.KEY].pop('contract_version')
    assert delivery.receipt(r, q)['state'] == 'unconfirmed'
    assert phase(r, q)['stage'] == 'save_unconfirmed'


@pytest.mark.asyncio
async def test_unknown_contract_cannot_silently_close_a_delivery():
    r, p, h, q, blocks = await open_case()
    c = finish_call(r, q)
    r.checkpoint_base[delivery.KEY]['contract_version'] = 999
    await execute(r, p, h, q, [c], blocks)
    assert not json.loads(p.messages[-1]['content'])['ok']
    assert r.checkpoint_base[delivery.KEY]['delivery_complete'] is False


@pytest.mark.asyncio
async def test_unreviewed_change_cannot_be_closed_by_text_control():
    r, p, h, q, blocks = await open_case()
    r.task_unreviewed_changes = ('new requirement still under review',)
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    assert json.loads(p.messages[-1]['content'])['code'] == 'CONTENT_DELIVERY_INPUT_REVIEW_REQUIRED'
    assert delivery.is_open(r, q)


@pytest.mark.asyncio
async def test_closed_text_keeps_accepted_image_as_waiting_not_completed():
    from services.tools import ToolCall
    from services.tools.catalog import build_capability_catalog
    from services.task_execution.model_directed import record_calls
    from services.task_execution.reducer import digest, reserve_operation, record_operation
    from services.task_execution.direct_loop import end_candidate
    r, p, h, q, blocks = await open_case()
    q = semantic_request(q, 'write_then_submit_images', target={'kind': 'current', 'basis': 'current_input'})
    rr.freeze(r, q, q.params['_ecom_workflow']['request_context']['target'])
    args = {'mode': 'text_to_image', 'prompt': '真实原稿', 'aspect_ratio': '1:1'}
    state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall('image', 'generate_image', args)], build_capability_catalog(),
        input_sha256=digest(sorted(getattr(r, 'task_direct_seen', ()))))
    step = next(b.step_id for b in state.call_bindings if b.call_id == 'image')
    state, op, _ = reserve_operation(state, expected_revision=state.revision, step_id=step,
        capability='platform.generate_image', effect_key='accepted-image', effect_version=1,
        arguments=args, owner_task_id=r.task_id, invocation_id='image')
    op = op.model_copy(update={'tool_name': 'generate_image'})
    state = state.model_copy(update={'operations': (op,)})
    r.task_execution_state = record_operation(state, op.id, owner_task_id=r.task_id,
        status='accepted', receipt_ref='native-image:waiting')
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    assert json.loads(p.messages[-1]['content'])['ok']
    assert delivery.receipt(r, q)['state'] == 'complete'
    assert end_candidate(r.task_execution_state).status == 'waiting_dependencies'
    assert r.task_execution_state.operations[0].status == 'accepted'
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_scope_denial_never_returns_other_actors_saved_references():
    r, p, h, q, blocks = await open_case()
    c = finish_call(r, q)
    other = str(uuid4())
    p.execution_context = replace(p.execution_context, actor_user_id=other, workspace_owner_id=other)
    await execute(r, p, h, q, [c], blocks)
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_SOURCE_SCOPE_DENIED'
    assert 'delivery' not in result
    assert delivery.is_open(r, q)


@pytest.mark.asyncio
async def test_waiting_images_do_not_bypass_an_immediate_file_obligation():
    from services.task_execution.completion import execution_required
    r, p, h, q, blocks = await open_case()
    q = semantic_request(q, 'write_then_submit_images', target={'kind': 'current', 'basis': 'current_input'},
        media={'tool': 'generate_image', 'wait_all': True}, deliveries=['code_execute'])
    rr.freeze(r, q, q.params['_ecom_workflow']['request_context']['target'])
    pending = execution_required(r, q, prepared=p, blocks=blocks)
    assert pending and pending['delivery_kind'] == 'file'
    assert 'next_tool' not in pending


@pytest.mark.asyncio
async def test_closed_plan_selected_text_and_specs_reach_frozen_image_request_unchanged():
    from services.handlers.chat_image_request import freeze_image_request, verify_frozen_request
    doc = {'shared_blocks': [{'text': '## 参考判断\n\n这是产品摄影，模式B。'}], 'items': [
        {'title': '方案一', 'blocks': [{'text': '# 方案一\n\n蓝色封面。'}]},
        {'title': '方案二', 'blocks': [{'text': '# 方案二'},
            {'text': '## 正向要求\n\n保留产品真实结构，柔和侧光。'},
            {'text': '## 负向要求\n\n不变形，不加水印。'}],
            'options': {'aspect_ratio': '3:4', 'resolution': '1K', 'output_format': 'png'}}]}
    r, p, h, q, blocks = await open_case(document=doc)
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    row, = co.catalog(r.task_execution_state)
    source = {'artifact_id': row['artifact_id'], 'revision': row['revision'], 'item_index': 2,
              'block_ids': [b['block_id'] for b in row['items'][1]['blocks'][1:]]}
    native, proof = co.compile_input(r.task_execution_state, 'generate_image', {}, source)
    native.pop('references', None)
    frozen = freeze_image_request(native, [], origin={'artifact_id': row['artifact_id']}, max_requests=1, max_credits=300)
    verify_frozen_request(frozen)
    expected = '## 正向要求\n\n保留产品真实结构，柔和侧光。\n\n## 负向要求\n\n不变形，不加水印。'
    assert frozen['prompt'] == expected == proof['text']
    assert frozen['aspect_ratio'] == '3:4' and frozen['resolution'] == '1K' and frozen['output_format'] == 'png'
    assert '模式B' not in frozen['prompt'] and '方案二' not in frozen['prompt']
    assert len(co.objects(r.task_execution_state)) == 1


@pytest.mark.asyncio
async def test_final_save_does_not_end_a_write_then_image_task_when_continue_flag_is_missing():
    from services.adapters.types import StreamChunk, ToolCallDelta
    r, p, h, q, _ = await open_case()
    # New writing goal, with the current saved batch deliberately superseded.
    r.checkpoint_base.pop(delivery.KEY)
    q = semantic_request(q, 'write_then_submit_images', target={'kind': 'current', 'basis': 'current_input'})
    rr.freeze(r, q, q.params['_ecom_workflow']['request_context']['target'])
    rounds = []
    async def stream(**kwargs):
        rounds.append(kwargs)
        if len(rounds) == 1:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='final-draft', name=co.SAVE,
                arguments_delta=json.dumps({'text': '新稿完整原文', 'delivery_complete': True}))])
        else:
            yield StreamChunk(content='已经出图。', finish_reason='stop')
    _, blocks, totals = await run_content_loop(r, p, h, q, stream)
    assert len(rounds) > 1 and not r.task_execution_state.operations
    assert r.task_execution_state.status == 'partial'
    assert '已经出图' not in totals.text
    assert any('尚未提交' in b.get('text', '') for b in blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', [SafePoint.BEFORE_TOOL, SafePoint.AFTER_TOOL])
@pytest.mark.parametrize('command', ['pause', 'cancel'])
async def test_control_at_close_checkpoint_preserves_confirmed_boundary(boundary, command):
    from services.conversation_commands import ConversationCommand, CommandType
    from services.conversation_state import ConversationPauseRequested, ConversationStopRequested
    enabled = False
    async def checkpoint(point, payload):
        if enabled and point == boundary:
            r.push(ConversationCommand(command_id='control-close', command_type=CommandType(command),
                conversation_id=r.conversation_id, task_id=r.task_id))
        return {'outcome': 'saved'}
    r, p, h, q, blocks = await open_case(checkpoint)
    enabled = True
    with pytest.raises((ConversationPauseRequested, ConversationStopRequested)):
        await execute(r, p, h, q, [finish_call(r, q)], blocks)
    if boundary == SafePoint.BEFORE_TOOL:
        assert delivery.is_open(r, q)
        assert r.checkpoint_base[delivery.KEY]['closure']['phase'] == 'proposed'
    else:
        assert delivery.receipt(r, q)['state'] == 'complete'
        assert r.checkpoint_base[delivery.KEY]['closure']['phase'] == 'committed'
        assert p.messages[-1]['role'] == 'tool'
    assert len(co.objects(r.task_execution_state)) == 1
