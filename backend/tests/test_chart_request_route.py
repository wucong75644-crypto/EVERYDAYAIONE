"""R02: router output crosses real workflow and adapter boundaries."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import get_settings
from schemas.message import TextPart
from services.adapters.types import StreamChunk
from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
from services.handlers.chat.execution_engine import _run_loop
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution import request_resolution as rr, request_window as window
from services.tools import build_legacy_catalog
from services.tools.resource_access import resource_boundary
from tests.test_model_directed_loop import case

TEXT = '某店铺有1000人访问，300人加购，150人提交订单，120人付款，最终100人签收。请用一张交互式柱状图展示各环节人数，再用一张流程图展示转化过程，两张图都需要。'
CURRENT = dict(kind='current', basis='current_input')


async def routed(monkeypatch, revision, plan, intent, text=TEXT, *, wait=False, deliveries=(), limit=None, rejected=()):
    r, p, h, q = case()
    anchor = str(r.task_bootstrap.input_message_id)
    q = replace(q, content=[TextPart(text=text)],
                context_anchor=SimpleNamespace(input_message_id=anchor, base_revision=revision))
    r.checkpoint_base[rr.CONTEXT] = dict(input_message_id=anchor, catalog_version=2, context_revision=revision,
        image_reference_version=1, requests=[dict(message_id=anchor, task_id=r.task_id, source_sha256='a'*64,
            root_task_id=r.task_id, images=[], text_excerpt=text)])
    if revision and rejected:
        from uuid import uuid4
        previous = str(uuid4())
        rr.context(r)['requests'].append(dict(message_id=previous, root_task_id=str(uuid4()),
            source_sha256='b'*64, text_excerpt='按刚才的结果导出Excel。', images=[],
            resolution=dict(input_message_id=previous, status='resolved', focus='current_request',
                target=dict(CURRENT, source_message_id=previous),
                action=dict(intent='other', request_context=dict(deliveries=['code_execute'])))))
    p.messages[-1]['content'] = text
    p.content_controls_available = True
    p.adapter.provider, p.adapter.model_id = 'dashscope', 'qwen3.8-flash'
    # Match the interactive host binding before dispatch and receipt projection.
    p.execution_context = replace(p.execution_context, resource_access=resource_boundary(h).as_dict(), feature_flags={
        **p.execution_context.feature_flags, 'sandbox_enabled': True, 'file_workspace_enabled': True})
    p.core_tools.extend(build_legacy_catalog().require(name).to_schema()
                        for name in ('code_execute', 'generate_image'))
    w = object.__new__(EcommerceWorkflow)
    w.prepared = p
    w.activated = AsyncMock()
    w.runtime, w.request, w.handler = r, q, h
    w.route = w.previous = None
    w.save = AsyncMock()
    w.input = [{'type': 'text', 'text': text}]
    answer = dict(kind='ordinary_image', mode='new', reuse_through_stage=0,
                  intent=intent,
                  image_count=None if plan is None else 2,
                  image_execution='not_requested' if intent in {'other', 'write'} else 'requested',
                  request_context=dict(target=CURRENT, focus='current_request', image_plan=plan,
                                       media={'tool': 'generate_image'} if intent == 'write' else {}))
    answer['request_context']['deliveries'] = list(deliveries)
    if limit:
        answer['action_limit'] = limit
    if wait:
        answer['request_context']['media'] = dict(tool='generate_image', wait_all=True)
        answer['action_limit'] = 'explain'
    router = SimpleNamespace(close=AsyncMock(), call_tool_model=AsyncMock(return_value={'choices': [
        {'message': {'tool_calls': [{'function': {'name': 'select_image_workflow',
                                                'arguments': json.dumps(answer)}}]}}]}))
    if rejected:
        import copy
        valid = router.call_tool_model.return_value
        invalid = copy.deepcopy(valid)
        answer['request_context']['deliveries'] = list(rejected)
        invalid['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = json.dumps(answer)
        router.call_tool_model.side_effect = [invalid,valid]
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=True, intent_router_enabled=True, dashscope_api_key='offline',
                                                    intent_router_model='offline', intent_router_timeout=5))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.intent_router.IntentRouter', lambda: router)
    await w.identify()
    if rejected:
        assert router.call_tool_model.await_count == 2
        correction = json.loads(router.call_tool_model.await_args.kwargs['text'])['available_context']['routing_parameter_correction']
        assert correction['rejected_arguments']['request_context']['deliveries'] == list(rejected)
        assert correction['issues'][0]['path'] == '$.request_context.deliveries[0]'
    else:
        router.call_tool_model.assert_awaited_once()
    schema = router.call_tool_model.await_args.kwargs['tools'][0]['function']['parameters']
    assert set(schema['properties']['request_context']['properties']['deliveries']['items']['enum']) == {'file','video','document','image'}
    assert json.loads(router.call_tool_model.await_args.kwargs['text'])['raw_user_input'][0]['text'] == text
    assert not rr.binding(r).get('rejection')
    if deliveries:
        assert window.action(r, q).request_context['deliveries'] == list(deliveries)
    assert rr.binding(r).get('proposal', {}).get('intent', 'other') == intent
    p.ecom_workflow = w
    return r, p, h, q


@pytest.mark.parametrize('revision', [0, 4])
@pytest.mark.parametrize(('intent', 'plan'), [
    ('other', None), ('write_then_submit_images', False), ('write_then_submit_images', True),
    ('write', True), ('generate', False),
])
@pytest.mark.parametrize('delivery', [(), ('code_execute',)])
async def test_chart(monkeypatch, revision, plan, intent, delivery):
    await run_charts(monkeypatch, revision, plan, intent, delivery, False)


async def test_real_chart_call_is_not_an_export(monkeypatch):
    await run_charts(monkeypatch, 4, None, 'other', (), True)


async def run_charts(monkeypatch, revision, plan, intent, delivery, export):
    r, p, h, q = await routed(monkeypatch, revision, plan, intent, rejected=delivery,
        text=TEXT + ('同时导出文件。' if export else ''), deliveries=['file'] if export else [])
    from services.adapters.types import ToolCallDelta
    import hashlib
    from uuid import UUID, uuid4
    from services.agent.agent_result import AgentResult
    from services.tools import ToolCall, ToolDispatcher, ToolExecutionService
    from tests.test_task_execution_sandbox import Store, execute as managed
    from services.sandbox.emit_protocol import install_emit_in_globals
    from services.handlers.chat.outcome_builder import build_content_parts
    from schemas.message import Message

    labels = ['访问', '加购', '提交订单', '付款', '签收']
    values = [1000, 300, 150, 120, 100]
    option = {'xAxis': {'type': 'category', 'data': labels}, 'yAxis': {'type': 'value'},
              'series': [{'type': 'bar', 'data': values}]}
    source = 'flowchart LR\n' + ' --> '.join(
        f'{node}[{label} {value}]' for node, label, value in zip('ABCDE', labels, values))
    order = ['chart', 'diagram'] if not revision else ['diagram', 'chart']
    payload = {'chart': option, 'diagram': source}
    code = '\n'.join(f'emit_{kind}({payload[kind]!r})' for kind in order)

    async def execute(calls, *args, **kwargs):
        raw, = calls
        assert raw['name'] == 'code_execute'
        assert json.loads(raw['arguments'])['code'] == code
        namespace = {}
        h._pending_emit_payloads = []
        install_emit_in_globals(namespace, h._pending_emit_payloads)
        for kind in order:
            namespace[f'emit_{kind}'](payload[kind])
        store = Store(r.task_execution_state, UUID(r.turn_id))
        r.task_operation_store = store
        h._actor_runtime, h._actor_enabled, h._actor_invocation_store = r, True, object()
        h._actor_turn_id, h._actor_execution_token = r.turn_id, str(uuid4())
        outcome = AgentResult('已展示', emit_payloads=h._pending_emit_payloads, metadata={
            'code_execution': dict(phase='finished', kernel_status='ok', request_id='offline',
                                   code_sha256=hashlib.sha256(code.encode()).hexdigest())})
        service = ToolExecutionService(store.registry, ToolDispatcher({
            ('legacy', 'code_execute'): AsyncMock(return_value=outcome)}))
        call = ToolCall(raw['id'], raw['name'], json.loads(raw['arguments']))
        result = await managed(r, h, replace(p.execution_context, call_id=raw['id']), call, service)
        assert result.status == 'success'
        assert store.state.operations[0].status == 'completed'
        return [(raw, result, False, '已展示')]

    h._execute_tool_calls.side_effect = execute
    blocks = []
    sent = []

    async def model(**kwargs):
        sent.append(kwargs)
        names = [s['function']['name'] for s in kwargs['tools']]
        assert {'code_execute', 'resolve_request_target'} <= set(names)
        assert len(names) == len(set(names))
        if intent == 'write':
            assert 'generate_image' not in names
        if intent == 'generate':
            assert 'generate_image' in names
        assert kwargs['enable_builtin_tools'] and kwargs['tool_choice'] == 'auto'
        assert 'response_format' not in kwargs
        if len(sent) == 1:
            from tests.tool_runtime_support import sampled_attempt
            yield StreamChunk(attempt_context=sampled_attempt(kwargs['tools'], kwargs['tool_choice']),
                tool_calls=[ToolCallDelta(index=0, id='draw', name='code_execute',
                arguments_delta=json.dumps(dict(code=code, description='展示转化过程')))], finish_reason='tool_calls')
            return
        yield StreamChunk(content='转化分析', finish_reason='stop')

    p.stream_kwargs = dict(enable_builtin_tools=True, tool_choice='auto')
    p.adapter.stream_chat = model
    totals = StreamTotals()
    await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                    sink=CollectingExecutionSink(), totals=totals, blocks=blocks, runtime=r)
    expected = '本轮未交付文件。' if export else '转化分析'
    assert totals.text == expected
    assert len(sent) == 2
    h._execute_tool_calls.assert_awaited_once()
    from services.handlers.chat.execution_engine import _build_replay_context, _initial_replay_blocks
    replay = _build_replay_context(p.messages, blocks, 1)
    recovered = _initial_replay_blocks(json.loads(json.dumps(replay)))
    assert recovered == blocks
    if export:
        from services.handlers.chat.content_tools import delivery_evidence
        assert delivery_evidence(r,p,recovered,'file') == (None,False)
        operation, = r.task_execution_state.operations
        step, = [b for b in recovered if b['type']=='tool_step' and b['tool_call_id']==operation.invocation_id]
        assert step['tool_name'] == operation.tool_name
        assert step['emitted_kinds'] == ['chart','diagram']
        step['emitted_kinds'].append('file')
        assert delivery_evidence(r,p,recovered,'file') == (None,True)
        step.pop('emitted_kinds')
        assert delivery_evidence(r,p,recovered,'file') == (None,True)
    message = Message(id='m1', conversation_id=r.conversation_id, role='assistant',
                      created_at='2026-12-20T00:00:00Z', content=build_content_parts(blocks, fallback_text=''))
    parts = Message.model_validate_json(message.model_dump_json()).content
    assert [part.text for part in parts if part.type == 'text'] == [expected]
    charts = [part for part in parts if part.type in order]
    assert [part.type for part in charts] == order
    assert charts[order.index('chart')].option == option
    assert charts[order.index('diagram')].source == source
    from services.task_execution.completion import image_progress
    assert image_progress(r, q) is None
    assert window.action(r, q).image_count is None
    assert [op.tool_name for op in r.task_execution_state.operations] == ['code_execute']
    assert r.task_execution_state.status == ('partial' if export else 'completed')


@pytest.mark.parametrize('intent', ['write', 'generate', 'write_then_submit_images'])
async def test_model_correction_is_not_a_new_execution_request(monkeypatch, intent):
    from services.task_execution.contracts import TaskError
    from tests.test_model_directed_loop import execute
    from tests.test_task_execution_model_bridge import call

    r, p, h, q = await routed(monkeypatch, 4, intent != 'generate', intent)
    frame = dict(target=CURRENT, focus='current_request')
    if intent != 'generate':
        assert rr.check_image_execution(r, q)
        with pytest.raises(TaskError, match='IMAGE_EXECUTION_NOT_CONFIRMED'):
            await rr.select(r, q, p, dict(intent='generate', image_execution='requested', request_context=frame))
    await execute(r, p, h, q, [call(rr.SELECT, dict(intent='other', request_context=frame), 'repair')])
    assert json.loads(p.messages[-1]['content'])['status'] == 'target_selected'
    assert rr.check_image_execution(r, q)
    with pytest.raises(TaskError, match='IMAGE_EXECUTION_NOT_CONFIRMED'):
        await rr.select(r, q, p, dict(intent='generate', image_execution='requested', request_context=frame))
    h._execute_tool_calls.assert_not_awaited()


async def test_selected_authoring_keeps_current_quantity_and_strict_protocol(monkeypatch):
    from services.task_execution.completion import image_progress
    from tests.test_content_objects import run_content_loop

    intent = 'write_then_submit_images'
    r, p, h, q = await routed(monkeypatch, 0, True, intent, '帮我写两套设计方案，然后按方案生成两张图片。')
    assert image_progress(r, q) is None
    result = await rr.select(r, q, p, dict(intent=intent, image_execution='requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=True)))
    assert result['accepted'] is False
    assert image_progress(r, q)['expected'] == 2
    calls = []

    async def model(**kwargs):
        calls.append(kwargs)
        assert kwargs['tools'] == [] and kwargs['enable_builtin_tools'] is False
        assert 'tool_choice' not in kwargs
        assert kwargs['response_format']['json_schema']['name'] == 'image_plan'
        yield StreamChunk(content=json.dumps(dict(shared_blocks=[], items=[],
            clarification='请说明要设计的产品。')), finish_reason='stop')

    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert len(calls) == 1
    assert blocks[-1]['task_status'] == 'waiting_input'
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('revision', [0, 8])
@pytest.mark.parametrize('intent', ['generate', 'write_then_submit_images', 'write'])
async def test_free_reply_and_clarification_before_execution(monkeypatch, revision, intent):
    from tests.test_content_objects import run_content_loop

    r, p, h, q = await routed(monkeypatch, revision, intent != 'generate', intent)
    text = '请确认希望比较哪个阶段？' if revision else '访问到签收的转化率为 10%。'
    calls = []

    async def model(**kwargs):
        calls.append(kwargs)
        yield StreamChunk(content=text, finish_reason='stop')

    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(calls) == 1
    assert totals.text == text and blocks[-1]['text'] == text
    h._execute_tool_calls.assert_not_awaited()


async def test_direct_generation_keeps_original_receipt_protection(monkeypatch):
    from services.handlers.chat.content_tools import image_execution_request
    from services.task_execution.completion import image_progress
    from tests.test_request_completion_boundaries import accepted_image

    r, p, h, q = await routed(monkeypatch, 0, False, 'generate', '直接帮我生成一张海报。')
    assert rr.check_image_execution(r, q) is None
    assert not image_execution_request(q, r)
    accepted_image(r)
    assert image_execution_request(q, r)
    assert image_progress(r, q) == dict(expected=1, covered=1, published=0)
    assert '已受理' in rr.image_status_reply(r, q)


async def test_selection_cannot_transfer_proposal_or_cancel_wait(monkeypatch):
    from uuid import uuid4
    from services.task_execution.contracts import TaskError
    from services.task_execution.item_confirmation import directive

    intent = 'write_then_submit_images'
    r, p, h, q = await routed(monkeypatch, 4, True, intent, '先说计划，等我确认后再生成。', wait=True)
    old = str(uuid4())
    rr.context(r)['requests'].append(dict(message_id=old, root_task_id=str(uuid4()),
        source_sha256='b' * 64, images=[], text_excerpt='之前生成过两张图片。'))
    with pytest.raises(TaskError, match='IMAGE_EXECUTION_NOT_CONFIRMED'):
        await rr.select(r, q, p, dict(intent=intent, image_execution='requested',
            request_context=dict(focus='selected_target', target=dict(
                kind='request', basis='explicit_reference', source_message_id=old))))
    assert directive(q, r).wait_all
    assert window.action_limit(r, q) == 'explain'
    await rr.select(r, q, p, dict(intent='other', request_context=dict(target=CURRENT, focus='current_request')))
    assert directive(q, r).wait_all
    assert window.action_limit(r, q) == 'explain'
    assert rr.check_image_execution(r, q)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('requested,published', [(False,False), (True,False), (True,True)])
async def test_chart_and_file_are_independent(monkeypatch,requested,published):
    from services.handlers.chat.content_tools import requested_deliveries
    from tests.test_response_evidence import run_content_loop
    r,p,h,q = await routed(monkeypatch,4,None,'other','展示柱状图' + ('并导出文件' if requested else ''),
        deliveries=['file'] if requested else [], rejected=['code_execute'])
    r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    assert bool(requested_deliveries(q,r)) == requested
    blocks = [dict(type='chart',option={'series':[{'type':'bar','data':[1,2]}]})]
    if published:
        blocks.append(dict(type='file',url='https://example.invalid/report.xlsx'))
    async def model(**kwargs):
        yield StreamChunk(content='转化分析',finish_reason='stop')
    _,result,totals = await run_content_loop(r,p,h,q,model,blocks=blocks)
    assert result[0]['type'] == 'chart'
    assert totals.text == ('本轮未交付文件。' if requested and not published else '转化分析')


async def test_calculation_with_repeated_invalid_delivery_stays_unresolved(monkeypatch):
    from services.agent.image.ecommerce_planner.workflow import classify_current_window
    from services.task_execution.image_reference_catalog import for_runtime
    r,p,h,q = await routed(monkeypatch,0,None,'other','计算净销售额。')
    workflow = p.ecom_workflow
    from services.intent_router import IntentRouter
    router = IntentRouter()
    router.call_tool_model.reset_mock()
    fn = router.call_tool_model.return_value['choices'][0]['message']['tool_calls'][0]['function']
    args = json.loads(fn['arguments'])
    args['request_context']['deliveries'] = ['code_execute']
    fn['arguments'] = json.dumps(args)
    route = await classify_current_window(workflow.action_input(),context=workflow.action_context(),
                                          image_references=for_runtime(r))
    assert router.call_tool_model.await_count == 2
    assert route['kind'] == 'unavailable'
    assert route['rejection']['issues'][0]['path'] == '$.request_context.deliveries[0]'
    assert 'request_context' not in route


@pytest.mark.parametrize('wire', [('file',), ('video',), ('document','image','file')])
async def test_frozen_delivery_is_the_requested_output(monkeypatch,wire):
    images = 'image' in wire
    r,p,h,q = await routed(monkeypatch,0,images,'write_then_submit_images' if images else 'other',
        '保存图稿、生成图片并导出文件' if images else ('导出文件' if 'file' in wire else '生成视频'),
        deliveries=wire)
    raw = rr.binding(r)['action']['request_context']
    assert raw['deliveries'] == list(wire)
    r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    assert window.projection(r,q)['request_context']['deliveries'] == list(wire)
    h._execute_tool_calls.assert_not_awaited()
