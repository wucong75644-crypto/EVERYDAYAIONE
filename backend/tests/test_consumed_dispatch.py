"""Exercise the consumer against actual adapter request bytes without network access."""
import json

import pytest

from services.handlers.chat.content_tools import DISCOVER, SCHEMAS
from tests.test_attempt_tools import dash, setup, MESSAGES, _collect_stream_response
from tests.test_discovery_reads import mixed, call
from services.model_tool_offer import consumed_functions
from services.handlers.chat.execution_engine import _execute_tools
from services.handlers.chat.execution_sink import CollectingExecutionSink


async def attempt(tools, choice='auto', builtin=False):
    wire = []
    session, *_ = setup(dash(wire), models=('qwen3.8-max', 'qwen3.8-flash'))
    try:
        result = await _collect_stream_response(session, messages=MESSAGES, tools=tools,
                                                enable_builtin_tools=builtin, tool_choice=choice)
        return result.attempt_context, wire[0]
    finally:
        await session.close()


@pytest.mark.parametrize('mode', ['local', 'none', 'missing', 'hosted', 'forced', 'dynamic'])
async def test_chat_consumption(monkeypatch, mode):
    r, p, h, q = mixed(monkeypatch)
    web = dict(p.content_visible_tools['web_search'], description='current attempt')
    if mode == 'dynamic':
        web['parameters'] = {'type': 'object', 'properties': {'query': {'enum': ['other']}},
                             'additionalProperties': False, 'required': ['query']}
    choice = {'type': 'function', 'function': {'name': DISCOVER}} if mode == 'forced' else (
        'none' if mode == 'none' else 'auto')
    ctx, body = await attempt([SCHEMAS[0], {'type': 'function', 'function': web}], choice, mode == 'hosted')
    p.consumed_attempt = None if mode == 'missing' else ctx
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, blocks=[], turn=0, turn_text='',
                         model_offer=consumed_functions(p.consumed_attempt), next_model_round=1,
                         previewed_call_ids=set(), cancellation_event=r.cancellation_event,
                         sink=CollectingExecutionSink(), calls=[call(DISCOVER, {'query': 'web_search'}, 'lookup'),
                               call('web_search', {'query': '天气'}, 'read')])
    results = {m['tool_call_id']: m['content'] for m in p.messages if m['role'] == 'tool'}
    assert h._execute_tool_calls.await_count == int(mode == 'local')
    assert set(results) == {'lookup', 'read'}
    lookup = json.loads(results['lookup'])
    if mode in ('local', 'dynamic'):
        sent = body['tools'][1]
        assert lookup['tools'] == [sent.get('function', sent)]
    elif mode == 'hosted':
        assert lookup['status'] == 'hosted' and not lookup['tools']
    elif mode == 'forced':
        assert not lookup['tools']
    else:
        assert lookup['submission_state'] == 'not_dispatched'


def sampling_session(calls, wire, mode):
    """A provider can return an unexpected call even if the request forbids it."""
    from copy import deepcopy
    import httpx

    def respond(request):
        wire.append(json.loads(request.content))
        if len(wire) == 1:
            delta = {'tool_calls': [
                {'index': i, 'id': key, 'type': 'function',
                 'function': {'name': name, 'arguments': json.dumps(args)}}
                for i, (key, name, args) in enumerate(calls)]}
        else:
            delta = {'content': '核对完成'}
        event = {'choices': [{'delta': delta, 'finish_reason': 'tool_calls' if 'tool_calls' in delta else 'stop'}]}
        return httpx.Response(200, text=f'data: {json.dumps(event)}\n\ndata: [DONE]\n\n')

    def prepare(_, kwargs):
        tools = deepcopy(kwargs['tools'])
        if mode == 'enum':
            web = next(t['function'] for t in tools if t['function']['name'] == 'web_search')
            web['parameters']['properties']['query']['enum'] = ['red']
        if mode == 'narrow':
            save = next(t['function'] for t in tools if t['function']['name'] == 'save_task_text')
            save['parameters']['properties']['document']['properties']['title']['enum'] = ['onlyTitle']
        if mode == 'none':
            kwargs = dict(kwargs, tool_choice='none')
        return dict(kwargs, tools=[] if mode == 'empty' else tools, enable_builtin_tools=False)

    from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
    adapter = DashScopeChatAdapter('test', 'qwen3.8-flash')
    adapter._client = httpx.AsyncClient(base_url='https://mock.invalid/v1', transport=httpx.MockTransport(respond))
    session, *_ = setup(adapter, models=(adapter.model_id, 'deepseek-v4-pro'), smart=False)
    session.request.retry_policy.prepare_stream = prepare
    return session


def paired(messages):
    sample, = [m['tool_calls'] for m in messages if m.get('tool_calls')]
    responses = [m for m in messages if m['role'] == 'tool']
    assert sorted(c['id'] for c in sample) == sorted(m['tool_call_id'] for m in responses)
    return {m['tool_call_id']: m['content'] for m in responses}


@pytest.mark.parametrize('host', ['web', 'actor', 'managed', 'loop'])
async def test_dynamic_siblings(monkeypatch, host):
    import asyncio
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_tool_loop_parallel import _make_executor, _make_hook_ctx
    from tests.tool_runtime_support import MockHandlerExecutor

    wire = []
    calls = [('wrong', 'web_search', {'query': 'blue'}), ('right', 'web_search', {'query': 'red'})]
    if host == 'loop':
        calls.insert(0, ('exit', 'route_to_chat', {}))
    session = sampling_session(calls, wire, 'enum')
    try:
        if host == 'loop':
            loop = _make_executor()
            loop.executor = MockHandlerExecutor(agent_domain='general')
            loop.model_gateway = session
            messages = list(MESSAGES)
            actual = []
            result = await loop.run(messages, loop.executor.tool_runtime.advertised(['web_search']),
                                    actual, _make_hook_ctx())
            assert result.text == '核对完成' and actual == ['web_search']
            loop.executor.handler.assert_awaited_once()
            assert loop.executor.handler.await_args.args[1] == {'query': 'red'}
            receipts = paired(messages)
            assert 'TOOL_NOT_OFFERED' in receipts['exit']
            assert json.loads(receipts['wrong'])['submission_state'] == 'not_dispatched'
        else:
            r, p, h, q = mixed(monkeypatch)
            r.wait_for_command = asyncio.Event().wait
            if host == 'actor':
                r.task_bootstrap = None
            p.model_gateway, p.stream_kwargs = session, {}
            await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                            sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[],
                            runtime=None if host == 'web' else r)
            h._execute_tool_calls.assert_awaited_once()
            sent, = h._execute_tool_calls.await_args.args[0]
            assert json.loads(sent['arguments']) == {'query': 'red'}
            assert 'MODEL_TOOL_ARGUMENTS_INVALID' in str(paired(p.messages))
        assert len(wire) == 2
        web = next(t['function'] for t in wire[0]['tools'] if t['function']['name'] == 'web_search')
        assert web['parameters']['properties']['query']['enum'] == ['red']
    finally:
        await session.close()


@pytest.mark.parametrize('mode', ['none', 'empty'])
@pytest.mark.parametrize('name', ['save_task_text', 'update_task_plan'])
async def test_no_proposal_preview_or_plan(monkeypatch, mode, name):
    import asyncio
    from services.task_execution import content_delivery
    from tests.test_content_objects import document, run_content_loop

    checkpoints, wire = [], []

    async def save(_, payload):
        checkpoints.append(payload.get(content_delivery.KEY, {}).get('phase'))
        return {'outcome': 'saved'}

    r, p, h, q = mixed(monkeypatch, save)
    r.wait_for_command = asyncio.Event().wait
    args = {'document': document()} if name == 'save_task_text' else {
        'steps': [{'step': '整理原图', 'status': 'in_progress'}]}
    p.model_gateway = sampling_session([('c', name, args)], wire, mode)
    try:
        _, blocks, _ = await run_content_loop(r, p, h, q, None)
        assert 'proposed' not in checkpoints and not r.task_direct_plan
        assert [b.get('text') for b in blocks] == ['核对完成']
        assert 'TOOL_NOT_OFFERED' in str(paired(p.messages))
        h._execute_tool_calls.assert_not_awaited()
    finally:
        await p.model_gateway.close()


@pytest.mark.parametrize('name,purpose', [('file_analyze', '分析文件'), ('code_execute', '导出报告'),
                                          ('manage_scheduled_task', '定时提醒')])
async def test_discovery_scope_after_wait(monkeypatch, name, purpose):
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock
    from services.handlers.chat import content_tools
    from services.tools import build_legacy_catalog
    from services.tools import runtime_context as facts

    r, p, h, q = mixed(monkeypatch)
    p.execution_context = replace(p.execution_context, org_id='org-1', authorized_tool_names=frozenset({name}),
        authorization_snapshot={'required_permissions': ['read_a']},
        feature_flags={**p.execution_context.feature_flags, 'file_workspace_enabled': True, 'sandbox_enabled': True})
    host = p.execution_context
    identity = Mock(return_value=(False, True))
    monkeypatch.setattr(facts, '_check_identity', identity)
    checks = AsyncMock(side_effect=[{'read_a'}, set(), {'read_a'}, {'read_a'}])
    monkeypatch.setattr('services.permissions.checker.PermissionChecker.check_many', checks)
    tool = build_legacy_catalog().require(name).to_schema()
    for i, provided in enumerate((True, True, False, True)):
        p.consumed_attempt, _ = await attempt([SCHEMAS[0]] + ([tool] if provided else []))
        await _execute_tools(runtime=r, prepared=p, handler=h, request=q, blocks=[], turn=i, turn_text='',
            model_offer=consumed_functions(p.consumed_attempt), next_model_round=i+1, previewed_call_ids=set(),
            cancellation_event=r.cancellation_event, sink=CollectingExecutionSink(),
            calls=[call(DISCOVER, {'query': key}, f'{i}-{j}') for j, key in enumerate((name, purpose))])
        exact, goal = [json.loads(m['content']) for m in p.messages if m['role'] == 'tool'][-2:]
        assert identity.call_count == checks.await_count == i+1
        if i == 1:
            assert all(name not in str(row) for row in (exact, goal))
        else:
            assert exact['status'] == ('ready' if provided else 'check_next_turn')
            assert name in {t['name'] for t in goal['tools']}
            assert ('parameters' in exact['tools'][0]) == provided
        assert p.execution_context.authorized_tool_names == host.authorized_tool_names
        assert set(content_tools.checkpoint_state(r).get('names', ())) <= {name}
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('mode', ['missing', 'transport', 'no_schema', 'none', 'other', 'required'])
async def test_loop_dispatch_requires_current_contract(mode):
    from dataclasses import replace
    from tests.test_tool_loop_parallel import _make_executor, _make_hook_ctx
    from tests.tool_runtime_support import MockHandlerExecutor, sampled_attempt

    loop = _make_executor()
    loop.executor = MockHandlerExecutor(agent_domain='general')
    ctx = _make_hook_ctx()
    selected = loop.executor.tool_runtime.advertised(['web_search'])
    tools = selected if mode != 'no_schema' else [{'type': 'function', 'function': {'name': 'web_search'}}]
    choice = {'other': {'type': 'function', 'name': 'another'}, 'none': 'none', 'required': 'required'}.get(mode)
    loop.consumed_attempt = sampled_attempt(tools, choice)
    if mode == 'transport':
        loop.consumed_attempt.tool_offer = replace(loop.consumed_attempt.tool_offer, evidence='transport_error')
    if mode == 'missing':
        loop.consumed_attempt = None
    before = list(selected)
    await loop._execute_tools([call('web_search', {'query': '天气'}, 'x')], selected, '', ctx)
    if mode == 'required':
        loop.executor.handler.assert_awaited_once()
        assert ctx.tools_called == ['web_search']
    else:
        loop.executor.handler.assert_not_awaited()
        assert not ctx.tools_called and selected == before
        assert loop._turn_tool_outcomes == [('web_search', None, 'not_dispatched')]
        reason = 'TOOL_OFFER_UNVERIFIED' if mode in ('missing', 'transport') else 'TOOL_NOT_OFFERED'
        assert reason in paired(ctx.messages)['x']


@pytest.mark.parametrize('mode', ['ordinary', 'narrow'])
async def test_only_valid_wire_save_can_resume_without_sampling(mode):
    import asyncio
    from copy import deepcopy
    from services.conversation_commands import SafePoint
    from services.task_execution.content_delivery import pending_response
    from tests.test_content_delivery_regression import case, document, co, run_content_loop, KEY

    snapshots, wire = [], []

    async def checkpoint(point, payload):
        if KEY in payload:
            snapshots.append((point, json.loads(json.dumps(payload))))
        return {'outcome': 'saved'}

    r, p, h, q = case(checkpoint)
    r.wait_for_command = asyncio.Event().wait
    args = {'document': document()}
    p.model_gateway = sampling_session([('save', co.SAVE, args)], wire, mode)
    try:
        await run_content_loop(r, p, h, q, None)
    finally:
        await p.model_gateway.close()
    actual = next(t['function'] for t in wire[0]['tools'] if t['function']['name'] == co.SAVE)
    title = actual['parameters']['properties']['document']['properties']['title']
    proposals = [s for _, s in snapshots if s[KEY]['phase'] == 'proposed']
    if mode == 'narrow':
        assert title['enum'] == ['onlyTitle'] and args['document']['title'] not in title['enum']
        assert not proposals and not co.objects(r.task_execution_state)
        assert 'CONTENT_OBJECT_INVALID' in str(paired(p.messages))
        frozen = next(s for _, s in snapshots if s[KEY]['phase'] == 'rejected')
    else:
        assert len(co.objects(r.task_execution_state)) == 1
        frozen, = [s for point, s in snapshots if point == SafePoint.BEFORE_TOOL and s in proposals]

    fresh, fp, fh, _ = case()
    fresh.task_bootstrap = r.task_bootstrap
    fresh.task_id, fresh.conversation_id, fresh.turn_id = r.task_id, r.conversation_id, r.turn_id
    fresh.checkpoint_base = frozen
    fp.messages, fp.execution_context = deepcopy(frozen['messages']), p.execution_context
    if mode == 'narrow':
        assert pending_response(fresh, q) is None
        assert not co.objects(fresh.task_execution_state)
        return

    async def no_sampling(**kwargs):
        pytest.fail('A valid pending save must not be sampled again')
        yield

    _, blocks, _ = await run_content_loop(fresh, fp, fh, q, no_sampling,
                                           blocks=deepcopy(frozen['content_blocks']))
    assert fresh.checkpoint_base[KEY]['phase'] == 'committed'
    assert len(co.objects(fresh.task_execution_state)) == 1 and blocks[-1]['content_artifact_id']
    fh._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('host', ['web', 'actor', 'managed'])
@pytest.mark.parametrize('source', ['', '查询原件'])
async def test_same_sample_result_requires_receipt(monkeypatch, host, source, reverse):
    import asyncio
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.stream_session import StreamTotals

    r, p, h, q = mixed(monkeypatch)
    r.wait_for_command = asyncio.Event().wait
    if host == 'actor':
        r.task_bootstrap = None
    items = [('source', source), ('child', '${source.path}'), ('leaf', '{{child.body}}'),
             ('free', 'source.path')]
    if reverse:
        items.reverse()
    calls = [(key, 'web_search', {'query': query}) for key, query in items]
    session = sampling_session(calls, [], 'default')
    try:
        p.model_gateway, p.stream_kwargs = session, {}
        await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[],
                        runtime=None if host == 'web' else r)
        sent = [json.loads(c['arguments'])['query']
                for batch in h._execute_tool_calls.await_args_list for c in batch.args[0]]
        assert sorted(sent) == sorted(['source.path'] + ([source] if source else []))
        receipts = paired(p.messages)
        assert len(receipts) == 4
        assert sum('TOOL_INPUT_DEPENDENCY_UNAVAILABLE' in str(v) for v in receipts.values()) == 2
    finally:
        await session.close()
