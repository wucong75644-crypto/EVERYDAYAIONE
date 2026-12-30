"""Target repair quantities and persisted clarification lifecycle boundaries."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from services.adapters.types import StreamChunk, ToolCallDelta
from services.agent.image.ecommerce_planner.workflow import ImageRequestContext, WorkflowBinding
from services.task_execution import request_resolution as rr, content_delivery as delivery, content_objects as co
from services.task_execution.completion import execution_required, awaiting_user_input, image_progress
from services.task_execution.request_window import action, resume_image_action
from services.task_execution.model_directed import record_calls
from services.task_execution.reducer import digest, reserve_operation, record_operation
from services.tools import ToolCall
from services.tools.catalog import build_capability_catalog
from tests.test_model_directed_loop import case, execute
from tests.model_update_fixtures import call
from tests.test_delivery_finish import open_case
from tests.test_content_objects import run_content_loop


def route_case(image_count=3):
    r, p, h, q = case()
    from tests.test_request_resolution import anchored_catalog
    q = anchored_catalog(r, q)
    frame = ImageRequestContext(target=rr.Target(kind='current', basis='current_input'), focus='current_request')
    bound = rr.freeze_frame(r, q, frame, 'generate', image_count=image_count)
    p.ecom_workflow = SimpleNamespace(value=WorkflowBinding(kind='ordinary_image', root_task_id=r.task_id,
        window_task_id=r.task_id, generation_run_id=str(uuid4()), intent='generate', image_count=image_count,
        input_revision=bound['input_revision'], request_context=frame), save=AsyncMock())
    return r, p, h, q, frame


def accepted_image(r, receipt_ref='native-image:accepted'):
    args = {'mode': 'text_to_image', 'prompt': '实际提示词', 'aspect_ratio': '1:1'}
    state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall('image-1', 'generate_image', args)], build_capability_catalog(),
        input_sha256=digest(sorted(getattr(r, 'task_direct_seen', ()))))
    step = next(b.step_id for b in state.call_bindings if b.call_id == 'image-1')
    state, op, _ = reserve_operation(state, expected_revision=state.revision, step_id=step,
        capability='platform.generate_image', effect_key='image-1', effect_version=1,
        arguments=args, owner_task_id=r.task_id, invocation_id='image-1')
    state = state.model_copy(update={'operations': tuple(
        existing.model_copy(update={'tool_name': 'generate_image', 'owner_turn_id': UUID(r.turn_id)}) if existing.id == op.id else existing
        for existing in state.operations)})
    r.task_execution_state = record_operation(state, op.id, owner_task_id=r.task_id,
        status='accepted', receipt_ref=receipt_ref)


@pytest.mark.asyncio
async def test_target_only_repair_preserves_count_in_both_action_and_workflow():
    r, p, h, q, frame = route_case()
    for _ in range(2):
        await rr.select(r, q, p, {'intent': 'generate', 'request_context': {
            'target': {'kind': 'current', 'basis': 'current_input'}, 'focus': 'current_request'}})
        assert action(r, q).image_count == p.ecom_workflow.value.image_count == 3
    accepted_image(r)
    pending = execution_required(r, q)
    assert pending and pending['remaining_items'] == 2
    assert image_progress(r, q) == {'expected': 3, 'covered': 1, 'published': 0}
    from services.task_execution.content_completion import incomplete_text
    assert incomplete_text(pending) == '本次还有 2 张图片未提交，其余任务请查看图片状态。'


@pytest.mark.asyncio
@pytest.mark.parametrize('intent', ['generate', 'write_then_submit_images'])
async def test_one_published_image_counts_in_its_continuation_without_resubmitting(intent):
    from dataclasses import replace
    from services.task_execution.contracts import ContinuationInput
    from services.task_execution.image_continuation import advance_images

    r, p, h, q, frame = route_case(image_count=1)
    if intent == 'write_then_submit_images':
        from services.task_execution.content_delivery import receipt
        rr.freeze_frame(r, q, frame, intent, image_count=1)
        p.content_controls_available = True
        await execute(r, p, h, q, [call(co.SAVE, {'document': {'items': [
            {'title': '原创方案', 'blocks': [{'title': '提示词', 'text': '深海主题笔记本。'}]}]},
            'continue_execution': True, 'show_content': True}, 'save-draft')])
        assert receipt(r, q)['state'] == 'complete'
    original_task, child_task = r.task_id, str(uuid4())
    accepted_image(r, receipt_ref=f'task:{child_task}')
    source = r.task_execution_state
    op, = source.operations
    part = {'type': 'image', 'url': 'https://example.invalid/image.png'}
    r.task_id = str(uuid4())
    q = replace(q, task_id=r.task_id)
    original_binding = copy.deepcopy(rr.binding(r))
    r.task_execution_state, images, failures = advance_images(source, [{
        'operation_id': op.id, 'child_task_id': child_task, 'user_id': str(source.actor_user_id),
        'org_id': None, 'conversation_id': str(source.conversation_id), 'status': 'completed',
        'origin': {'parent_task_id': original_task, 'tool_call_id': op.invocation_id, 'turn_id': r.turn_id},
        'part': part, 'part_sha256': digest(part), 'message_id': str(uuid4()),
        'message_content': [part], 'phase': 'published', 'message_status': 'completed',
        'generation_task_id': child_task, 'message_revision': 2,
    }], owner_task_id=r.task_id, base_revision=2)
    assert len(images) == 1 and not failures
    assert action(r, q).intent is None  # The new owner cannot use a stale decision.
    r.task_image_completion = ContinuationInput(
        logical_task_id=source.root_task_id, event_id=uuid4(), expected_revision=source.revision,
        conversation_id=source.conversation_id, actor_user_id=source.actor_user_id,
        execution_identity=source.execution_identity, source_message_ids=source.source_message_ids,
        base_context_revision=2, event_artifact_ids=(images[0]['artifact_id'],),
    )
    resume_image_action(r, q, source_owner_task_id=original_task, input_message_id=str(uuid4()))
    assert action(r, q).intent is None  # A different input may not inherit the decision.
    resume_image_action(r, q, source_owner_task_id=original_task,
                        input_message_id=original_binding['input_message_id'])
    assert action(r, q).image_count == 1
    assert rr.binding(r)['action'] == original_binding['action']
    from services.task_execution.delivery_evidence import read
    assert read(r, q).state == ('complete' if intent == 'write_then_submit_images' else 'missing')
    orig_turn = r.turn_id
    r.turn_id = str(uuid4())
    assert execution_required(r, q)['remaining_items'] == 1  # A different turn cannot claim this receipt.
    r.turn_id = orig_turn
    assert execution_required(r, q) is None
    assert rr.image_status_reply(r, q) == '本次图片任务已完成。'
    assert image_progress(r, q) == {'expected': 1, 'covered': 1, 'published': 1}

    p.ecom_workflow = None  # The frozen request supplies the standalone image count.

    async def unexpected_model_round(**kwargs):
        raise AssertionError('A published image must not reopen drafting or execution')
        yield  # Keep the adapter's async generator contract.

    _, blocks, totals = await run_content_loop(r, p, h, q, unexpected_model_round)
    assert r.task_execution_state.status == 'completed' and blocks == []
    assert not any(b.get('content_incomplete') for b in blocks)
    assert '尚未提交' not in totals.text
    assert len(r.task_execution_state.operations) == 1
    assert str(r.task_execution_state.operations[0].owner_task_id) == original_task
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_target_correction_does_not_inherit_a_previous_inputs_count():
    r, p, h, q, _ = route_case()
    from tests.test_request_resolution import anchored_catalog
    q = anchored_catalog(r, q, str(uuid4()))
    await rr.select(r, q, p, {'intent': 'generate', 'image_execution': 'requested', 'request_context': {
        'target': {'kind': 'current', 'basis': 'current_input'}, 'focus': 'current_request'}})
    assert action(r, q).image_count is None
    assert p.ecom_workflow.value.image_count is None


@pytest.mark.asyncio
async def test_failed_target_correction_restores_the_original_quantity():
    r, p, h, q, _ = route_case()
    before = copy.deepcopy(rr.binding(r))
    old_value = p.ecom_workflow.value
    p.ecom_workflow.save.side_effect = RuntimeError('save failed')
    with pytest.raises(RuntimeError):
        await rr.select(r, q, p, {'intent': 'generate', 'request_context': {
            'target': {'kind': 'current', 'basis': 'current_input'}, 'focus': 'current_request'}})
    assert rr.binding(r) == before
    assert p.ecom_workflow.value == old_value


@pytest.mark.asyncio
async def test_open_delivery_clarification_commits_waiting_state_and_question_once():
    r, p, h, q, blocks = await open_case()
    original = copy.deepcopy(co.objects(r.task_execution_state))
    rounds = []
    async def stream(**kwargs):
        rounds.append(True)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='ask', name=rr.RESPOND,
            arguments_delta=json.dumps({'purpose': 'clarification', 'text': '需要哪种光效？'}, ensure_ascii=False))])
    sink, result, totals = await run_content_loop(r, p, h, q, stream, blocks=blocks)
    assert len(rounds) == 1 and r.task_execution_state.status == 'waiting_input'
    assert delivery.is_open(r, q) and co.objects(r.task_execution_state) == original
    assert sum('需要哪种光效？' in block.get('text', '') for block in result) == 1
    assert totals.text.count('需要哪种光效？') == 1
    assert awaiting_user_input(r, q)
    assert r.checkpoint_base['_request_response_v1']['projected']


@pytest.mark.asyncio
async def test_clarification_keeps_inflight_image_on_receipt_wait_path():
    r, p, h, q, blocks = await open_case()
    accepted_image(r)
    await execute(r, p, h, q, [call(rr.RESPOND,
        {'purpose': 'clarification', 'text': '下一份需要哪种光效？'}, 'ask')], blocks)
    assert r.task_execution_state.status == 'waiting_dependencies'
    assert awaiting_user_input(r, q)
    assert r.task_execution_state.operations[0].status == 'accepted'
    assert delivery.is_open(r, q)


@pytest.mark.asyncio
async def test_native_continuation_carries_question_but_new_user_input_invalidates_it():
    r, p, h, q, blocks = await open_case()
    await execute(r, p, h, q, [call(rr.RESPOND,
        {'purpose': 'clarification', 'text': '需要哪种光效？'}, 'ask')], blocks)
    root = str(r.task_execution_state.root_task_id)
    old_state = r.task_execution_state
    r.task_id = str(uuid4())
    r.checkpoint_base['_continuation_input'] = {'logical_task_id': root}
    r.task_execution_state = old_state.model_copy(update={'status': 'active'})
    assert awaiting_user_input(r, q)
    from services.task_execution.model_bridge import review_model_completion
    from services.handlers.chat.execution_engine import _build_replay_context
    await review_model_completion(runtime=r, prepared=p, blocks=blocks,
        build_checkpoint=_build_replay_context, turn=0, next_model_round=1)
    assert r.task_execution_state.status == 'waiting_input'
    r.checkpoint_base.pop('_continuation_input')
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = str(uuid4())
    assert not awaiting_user_input(r, q)


@pytest.mark.asyncio
async def test_question_commit_failure_keeps_active_state_and_does_not_show_question():
    fail = False
    async def checkpoint(point, payload):
        if fail:
            raise RuntimeError('unconfirmed question')
        return {'outcome': 'saved'}
    r, p, h, q, blocks = await open_case(checkpoint)
    before = copy.deepcopy(r.task_execution_state)
    old_blocks = copy.deepcopy(blocks)
    fail = True
    with pytest.raises(RuntimeError):
        await execute(r, p, h, q, [call(rr.RESPOND,
            {'purpose': 'clarification', 'text': '需要哪种光效？'}, 'ask')], blocks)
    assert r.task_execution_state == before
    assert blocks == old_blocks
    assert '_request_response_v1' not in r.checkpoint_base


@pytest.mark.asyncio
async def test_answer_arriving_after_question_commit_reopens_model_window():
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    r, p, h, q, blocks = await open_case()
    sink = CollectingExecutionSink()
    original = sink.on_block
    async def answer_after_question(block):
        await original(block)
        if block.get('request_response_final'):
            r.checkpoint_base[rr.CONTEXT]['input_message_id'] = str(uuid4())
    sink.on_block = answer_after_question
    rounds = 0
    async def stream(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 2:
            assert r.task_execution_state.status == 'active'
            raise RuntimeError('answered question resumed model')
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='ask', name=rr.RESPOND,
            arguments_delta=json.dumps({'purpose': 'clarification', 'text': '需要哪种光效？'}, ensure_ascii=False))])
    with pytest.raises(RuntimeError, match='answered question resumed model'):
        await run_content_loop(r, p, h, q, stream, blocks=blocks, sink=sink)
    assert rounds == 2
