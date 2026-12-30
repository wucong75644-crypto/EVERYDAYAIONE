"""Resolved multi-item selections use the unchanged native image pipeline."""
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest

from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
from services.handlers.chat import content_tools
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution import saved_image_dispatch as dispatch
from services.tools import build_legacy_catalog
from tests.test_model_directed_loop import case, execute
from tests.test_task_execution_model_bridge import call


async def selected_case(indices=(1, 2, 3, 4, 5, 6), *, count=6, document=None):
    r, p, h, q = case()
    p.content_controls_available = True
    document = document or {'title': '已保存方案', 'items': [
        {'title': f'方案{i}', 'body': f'第{i}项完整原文，保留主体结构，禁止水印。',
         'options': {'aspect_ratio': '1:1', 'resolution': '1K', 'output_format': 'png'}}
        for i in range(1, count + 1)]}
    await execute(r, p, h, q, [call(co.SAVE, {'document': document}, 'save')])
    row, = co.catalog(r.task_execution_state)
    mid = str(uuid4())
    q = replace(q, context_anchor=SimpleNamespace(input_message_id=mid, base_revision=1))
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': mid, 'requests': []}
    frame = ImageRequestContext(target=rr.Target(kind='content', basis='explicit_reference',
        artifact_id=row['artifact_id'], revision=row['revision'], item_indices=indices),
        focus='selected_target', content_change='none')
    rr.freeze_frame(r, q, frame, 'execute_saved', image_count=len(indices))
    tool = build_legacy_catalog().require('generate_image').to_schema()
    tools = content_tools.model_tools([tool], saved_text_available=True, reuse_source=True)
    p.core_tools = [tool]
    p.content_visible_tools = {t['function']['name']: t['function'] for t in tools}
    return r, p, h, q, row


async def test_six_selected_saved_items_become_one_native_call_list_without_model_sampling():
    r, p, h, q, row = await selected_case()
    schema = copy.deepcopy(p.content_visible_tools)
    calls = await dispatch.prepare(r, q, p)
    assert len(calls) == 6
    assert [json.loads(c['arguments'])['content_source']['item_index'] for c in calls] == list(range(1, 7))
    assert all(c['name'] == 'generate_image' for c in calls)
    assert len({c['id'] for c in calls}) == 6
    assert p.content_visible_tools == schema
    assert set(schema['generate_image']['parameters']['properties']) == {'content_source'}
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()
    assert await dispatch.prepare(r, q, p) == []


async def test_only_selected_indices_in_original_order_are_scheduled():
    r, p, h, q, row = await selected_case((6, 2, 4))
    calls = await dispatch.prepare(r, q, p)
    assert [json.loads(c['arguments'])['content_source']['item_index'] for c in calls] == [6, 2, 4]


async def test_single_image_stays_on_original_path():
    r, p, h, q, row = await selected_case((3,))
    assert await dispatch.prepare(r, q, p) == []


@pytest.mark.parametrize('reason', ['disabled', 'cancelled', 'completion', 'ambiguous',
    'stale_input', 'waiting', 'edit', 'repeat', 'writing', 'inline', 'planner', 'changed_materials', 'stale_version'])
async def test_ineligible_requests_keep_original_flow(monkeypatch, reason):
    r, p, h, q, row = await selected_case()
    planner = False
    selected = r.checkpoint_base[rr.KEY]
    if reason == 'disabled':
        monkeypatch.setenv('CHAT_SAVED_IMAGE_DISPATCH_ENABLED', 'false')
    elif reason == 'cancelled':
        r.cancellation_event.set()
    elif reason == 'completion':
        r.task_image_completion = object()
    elif reason == 'ambiguous':
        selected['status'] = 'ambiguous'
    elif reason == 'stale_input':
        selected['input_revision'] = 'old'
    elif reason == 'waiting':
        selected['action']['request_context']['media'] = {'tool': 'generate_image', 'wait_all': True}
    elif reason in ('edit', 'repeat', 'writing'):
        selected['action']['intent'] = {'writing': 'write'}.get(reason, reason)
    elif reason == 'inline':
        p.content_visible_tools['generate_image']['parameters']['properties']['draft'] = {}
    elif reason == 'planner':
        planner = True
    elif reason == 'changed_materials':
        selected['action']['request_context']['materials'] = [{'reference': {
            'message_id': str(uuid4()), 'content_index': 0}, 'role': '新参考', 'usage': 'input'}]
    elif reason == 'stale_version':
        selected['target']['revision'] += 1
    assert await dispatch.prepare(r, q, p, server_image_plan=planner) == []
    assert dispatch.KEY not in r.checkpoint_base
    h._execute_tool_calls.assert_not_awaited()


async def test_stable_call_identities_and_new_input_identity():
    r, p, h, q, row = await selected_case()
    first = await dispatch.prepare(r, q, p)
    r.checkpoint_base.pop(dispatch.KEY)
    assert await dispatch.prepare(r, q, p) == first
    r.checkpoint_base.pop(dispatch.KEY)
    q = replace(q, context_anchor=SimpleNamespace(input_message_id=str(uuid4()), base_revision=2))
    frame = content_tools.semantic_context(None, r)
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = q.context_anchor.input_message_id
    rr.freeze_frame(r, q, frame, 'execute_saved', image_count=6)
    later = await dispatch.prepare(r, q, p)
    assert later and {c['id'] for c in first}.isdisjoint(c['id'] for c in later)


def native_resources(r):
    from services.handlers.chat_image_request import validate_single_image_request
    from services.tools.catalog import build_capability_catalog
    r.task_operation_store = SimpleNamespace(registry=build_capability_catalog())

    async def prepare_request(args, state, call_id, **kwargs):
        normal = validate_single_image_request({k: v for k, v in args.items()
            if k not in {'source_prompt', 'size_requirement'}}, 0)
        return {**args, **{k: normal[k] for k in ('model', 'resolution', 'output_format', 'aspect_ratio')}}, [], None
    r.task_image_resource_resolver = SimpleNamespace(prepare_request=prepare_request)


async def test_original_executor_receives_all_six_and_preserves_per_item_results():
    from services.agent.agent_result import AgentResult
    from services.task_execution.pending_batch import pending_calls
    r, p, h, q, row = await selected_case()
    calls = await dispatch.prepare(r, q, p)
    native_resources(r)

    async def native(calls, *args, **kwargs):
        return [(c, AgentResult('受理' if i != 2 else '单项失败', status='success' if i != 2 else 'error',
            metadata={'accepted': i != 2, 'completed': False,
                      **({'task_id': str(uuid4()), 'message_id': str(uuid4())} if i != 2 else {})}),
            i == 2, '受理' if i != 2 else '单项失败') for i, c in enumerate(calls)]
    h._execute_tool_calls.side_effect = native
    blocks = await execute(r, p, h, q, calls)
    h._execute_tool_calls.assert_awaited_once()
    dispatched = h._execute_tool_calls.call_args.args[0]
    assert len(dispatched) == 6
    assert [json.loads(c['arguments'])['prompt'].split('项')[0] for c in dispatched] == [f'第{i}' for i in range(1, 7)]
    assert all(json.loads(c['arguments'])['mode'] == 'text_to_image' for c in dispatched)
    assert not pending_calls(p.messages)[0]
    assert {m['tool_call_id'] for m in p.messages[-6:]} == {c['id'] for c in calls}
    assert len([b for b in blocks if b.get('tool_name') == 'generate_image']) == 6
    assert await dispatch.prepare(r, q, p) == []


async def test_actual_main_loop_dispatches_before_another_model_round_and_checkpoints_all_items(monkeypatch):
    from services.conversation_state import ConversationStopRequested
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    r, p, h, q, row = await selected_case()
    native_resources(r)
    saved = []

    async def checkpoint(point, payload):
        saved.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}
    r._replay_checkpoint_callback = checkpoint
    model = AsyncMock(side_effect=AssertionError('ready selection must dispatch before model resampling'))
    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', model)
    h._execute_tool_calls.side_effect = ConversationStopRequested('captured_native_dispatch')
    with pytest.raises(ConversationStopRequested, match='captured_native_dispatch'):
        await _run_loop(handler=h, request=q, prepared=p, runtime=r,
            cancellation_event=r.cancellation_event, sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[])
    model.assert_not_awaited()
    assert len(h._execute_tool_calls.call_args.args[0]) == 6
    payload = saved[-1]
    assert len(payload['messages'][-1]['tool_calls']) == 6
    assert payload[dispatch.KEY]['call_ids'] == [c['id'] for c in h._execute_tool_calls.call_args.args[0]]


async def test_purpose_marked_sources_keep_all_input_blocks_and_saved_materials():
    reference = {'message_id': str(uuid4()), 'content_index': 1}
    material = {'reference': reference, 'role': '原商品主体', 'usage': 'input'}
    doc = {'title': '完整方案', 'text_format': 'markdown_complete_v1',
        'shared_blocks': [{'text': '共用限制：不得更改商品结构。', 'purpose': 'input'}],
        'items': [{'title': f'方案{i}', 'materials': [material], 'blocks': [
            {'text': f'# 方案{i}\n仅供读者阅读的说明。', 'purpose': 'display'},
            {'text': f'正式提示词{i}：浅色桌面的原商品。', 'purpose': 'input'},
            {'text': '负面要求：禁止变形。', 'purpose': 'input'}]} for i in (1, 2)]}
    r, p, h, q, row = await selected_case((1, 2), count=2, document=doc)
    # Same real reference, differently worded role from the current user routing.
    r.checkpoint_base[rr.KEY]['action']['request_context']['materials'] = [{**material, 'role': '参考主体与风格'}]
    calls = await dispatch.prepare(r, q, p)
    assert len(calls) == 2
    for c in calls:
        ref = json.loads(c['arguments'])['content_source']
        compiled, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, ref,
                                      request_context=content_tools.semantic_context(q, r))
        assert '共用限制' in compiled['prompt'] and '正式提示词' in compiled['prompt']
        assert '禁止变形' in compiled['prompt'] and '仅供读者' not in compiled['prompt']
        assert compiled['references'] == [{**reference, 'role': '原商品主体'}]
        assert len(ref['block_ids']) == 3


async def test_unmarked_markdown_is_not_guessed_or_automatically_dispatched():
    doc = {'title': '旧稿', 'text_format': 'markdown_complete_v1', 'items': [
        {'blocks': [{'text': '# 阅读说明\n画面提示与解释混排。'}]} for _ in (1, 2)]}
    r, p, h, q, row = await selected_case((1, 2), count=2, document=doc)
    assert await dispatch.prepare(r, q, p) == []
    assert dispatch.KEY not in r.checkpoint_base


async def test_existing_uncertain_and_failed_operations_are_not_resubmitted():
    from services.agent.agent_result import AgentResult
    from services.task_execution.reducer import reserve_operation, record_operation
    r, p, h, q, row = await selected_case()
    first = await dispatch.prepare(r, q, p)
    native_resources(r)
    h._execute_tool_calls.side_effect = lambda calls, *a, **kw: [
        (c, AgentResult('受理', metadata={'accepted': True, 'task_id': str(uuid4())}), False, '受理') for c in calls]
    await execute(r, p, h, q, first[:2])
    for i, c in enumerate(h._execute_tool_calls.call_args.args[0]):
        state = r.task_execution_state
        b = next(b for b in state.call_bindings if b.call_id == c['id'])
        state, op, _ = reserve_operation(state, expected_revision=state.revision, step_id=b.step_id,
            capability='platform.generate_image', effect_key=f'prior-{i}', effect_version=1,
            arguments=json.loads(c['arguments']), owner_task_id=r.task_id, invocation_id=c['id'])
        r.task_execution_state = record_operation(state, op.id, owner_task_id=r.task_id,
            status='uncertain' if i == 0 else 'failed_before_dispatch')
    r.checkpoint_base.pop(dispatch.KEY)
    later = await dispatch.prepare(r, q, p)
    assert [json.loads(c['arguments'])['content_source']['item_index'] for c in later] == [3, 4, 5, 6]


async def test_followup_uses_authenticated_input_marker_without_extending_sql_keys(monkeypatch):
    from services.task_execution.followup import payload, FollowupObservation, WINDOW_CONTEXT_KEYS
    r, p, h, q, row = await selected_case()
    await dispatch.prepare(r, q, p)
    current = {**copy.deepcopy(r.checkpoint_base), 'messages': copy.deepcopy(p.messages)}
    previous = {**copy.deepcopy(current), dispatch.KEY: {'owner': 'previous-owner', 'input': 'previous-input'}}
    source = {'checkpoint': previous, 'state': r.task_execution_state.model_dump(mode='json'),
              'input_message_id': q.context_anchor.input_message_id, 'message': '六个方案都生成图片'}
    resumed = payload(source, current, task_id=r.task_id, turn_id=r.turn_id, model_round=1, usage={},
                      observation=FollowupObservation(relation='continue', evidence=(source['message'],)))
    assert dispatch.KEY not in WINDOW_CONTEXT_KEYS
    assert resumed['_task_followup_input_checkpoint'][dispatch.KEY] == current[dispatch.KEY]
    assert resumed[dispatch.KEY]['owner'] == 'previous-owner'
    r.checkpoint_base = resumed
    def must_not_reorganize(*args, **kwargs):
        raise AssertionError('authenticated current input already organized')
    monkeypatch.setattr('services.task_execution.content_action.evaluate', must_not_reorganize)
    assert await dispatch.prepare(r, q, p) == []
    current.pop(dispatch.KEY)
    resumed = payload(source, current, task_id=r.task_id, turn_id=r.turn_id, model_round=1, usage={},
                      observation=FollowupObservation(relation='continue', evidence=(source['message'],)))
    assert dispatch.KEY not in resumed['_task_followup_input_checkpoint']


async def test_pending_native_transcript_takes_precedence_over_new_scheduling():
    from services.handlers.chat.execution_engine import _assistant_tool_message
    r, p, h, q, row = await selected_case()
    calls = await dispatch.prepare(r, q, p)
    r.checkpoint_base.pop(dispatch.KEY)
    p.messages.append(_assistant_tool_message('', calls))
    p.messages.append({'role': 'tool', 'tool_call_id': calls[0]['id'], 'content': '已记录原回执'})
    assert await dispatch.prepare(r, q, p) == []
    assert dispatch.KEY not in r.checkpoint_base


async def test_pending_batch_recovery_keeps_original_ids_and_is_usable_when_dispatch_is_disabled(monkeypatch):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    from services.task_execution.pending_batch import recover_pending_batch, pending_calls
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    r, p, h, q, row = await selected_case()
    calls = await dispatch.prepare(r, q, p)
    p.messages.append(_assistant_tool_message('', calls))
    p.messages.append({'role': 'tool', 'tool_call_id': calls[0]['id'], 'content': '原图片已受理'})
    monkeypatch.setenv('CHAT_SAVED_IMAGE_DISPATCH_ENABLED', 'false')
    replayed = []

    async def reconcile(**kwargs):
        assert kwargs['assistant_already_present'] and kwargs['recovery_only']
        replayed.extend(c['id'] for c in kwargs['calls'])
        # This boundary only restores receipts / closes unknown invocations.
        # Original ImageOperations tests exercise the real no-resubmit policy.
        for c in kwargs['calls']:
            p.messages.append({'role': 'tool', 'tool_call_id': c['id'], 'content': '原生账本核实结果'})
    await recover_pending_batch(prepared=p, runtime=r, request=q, handler=h,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[], cancellation_event=r.cancellation_event,
        model_round=1, execute_tools=reconcile, repeated_tool_call_guard=None)
    assert replayed == [c['id'] for c in calls[1:]]
    assert not pending_calls(p.messages)[0]
    assert await dispatch.prepare(r, q, p) == []
    h._execute_tool_calls.assert_not_awaited()


async def test_wrong_execution_owner_cannot_schedule():
    r, p, h, q, row = await selected_case()
    r.checkpoint_base[rr.KEY]['execution_task_id'] = str(uuid4())
    assert await dispatch.prepare(r, q, p) == []


async def test_historical_source_handoff_carries_all_six_calls_and_current_dispatch_marker():
    from services.task_execution.followup import FollowupRestart
    r, p, h, q, row = await selected_case()
    source = {'state': r.task_execution_state.model_dump(mode='json'),
              'checkpoint': {**copy.deepcopy(r.checkpoint_base), 'messages': copy.deepcopy(p.messages)},
              'input_message_id': q.context_anchor.input_message_id, 'message': '六个方案全部生成图片'}
    from services.task_execution.reducer import digest
    source['source_sha256']=digest(source['checkpoint'])
    frame = content_tools.semantic_context(q, r)
    r.task_execution_state = None
    r.task_id = str(uuid4())
    q = replace(q, task_id=r.task_id)
    p.execution_context = replace(p.execution_context, task_id=r.task_id)
    r.task_followup_candidate = source
    rr.freeze_frame(r, q, frame, 'execute_saved', image_count=6)
    r.task_followup_adopt = AsyncMock(return_value={'outcome': 'saved', 'delivery_context': {'resume': True}})
    calls = await dispatch.prepare(r, q, p)
    assert len(calls) == 6
    assert r.task_execution_state is None  # Read-only organization never adopts ownership.
    r.task_followup_adopt.assert_not_awaited()
    with pytest.raises(FollowupRestart):
        await execute(r, p, h, q, calls)
    r.task_followup_adopt.assert_awaited_once()
    merged = r.task_followup_adopt.call_args.args[2]
    original_calls = merged['_task_followup_input_checkpoint']['_content_response_v1']['calls']
    assert [c['id'] for c in original_calls] == [c['id'] for c in calls]
    marker = merged['_task_followup_input_checkpoint'][dispatch.KEY]
    assert marker['call_ids'] == [c['id'] for c in calls]
    assert marker['owner'] == r.task_id
    assert dispatch.KEY not in merged
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('change', ['input', 'selection', 'cancel'])
async def test_source_lookup_race_discards_outdated_scheduling(monkeypatch, change):
    from services.task_execution import content_source
    r, p, h, q, row = await selected_case()
    original = content_source.resolve

    async def lookup(*args, **kwargs):
        source = await original(*args, **kwargs)
        if change == 'input':
            q.context_anchor.input_message_id = str(uuid4())
        elif change == 'selection':
            r.checkpoint_base[rr.KEY]['target']['item_indices'] = [1, 3]
        else:
            r.cancellation_event.set()
        return source
    monkeypatch.setattr(content_source, 'resolve', lookup)
    assert await dispatch.prepare(r, q, p) == []
    assert dispatch.KEY not in r.checkpoint_base
    h._execute_tool_calls.assert_not_awaited()


async def test_explicit_image_dependency_stays_with_original_scheduler():
    from services.task_execution.contracts import PlanStep
    r, p, h, q, row = await selected_case()
    original = r.task_execution_state
    steps = (PlanStep(id='base-image', title='先生成底图', capability='platform.generate_image'),
             PlanStep(id='dependent-image', title='根据底图编辑', capability='platform.generate_image',
                      depends_on=('base-image',)))
    r.task_execution_state = original.model_copy(update={'steps': (*original.steps, *steps)})
    assert await dispatch.prepare(r, q, p) == []
    assert dispatch.KEY not in r.checkpoint_base
    h._execute_tool_calls.assert_not_awaited()
