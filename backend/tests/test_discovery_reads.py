import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from services.handlers.chat.content_tools import DISCOVER
from services.tools import ToolPolicy
from services.tools.runtime_context import chat_context
from services.tools.catalog import build_tool_catalog
from services.tools.spec import thaw
from tests.test_tool_production_integration import ChatHarness, setup
from services.agent.web_search.contracts import SearchResponse
from services.file_executor import FileExecutor
from tests.test_model_directed_loop import call, case, execute


def bind_workspace(prepared, harness, request):
    # Use the same authenticated interactive scope for execution and disclosure.
    ctx = prepared.execution_context
    actual = chat_context(harness, user_id=request.user_id, conversation_id=request.conversation_id,
                          task_id=request.task_id, permission_mode=ctx.permission_mode)
    prepared.execution_context = replace(ctx, resource_access=actual.resource_access)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('name,args', [('web_search', {'query': '天气'}), ('file_search', {'keyword': '报告'})])
async def test_discovery_read(setup, monkeypatch, reverse, name, args):
    r, p, h, q = case()
    p.content_controls_available = True
    p.content_visible_tools = {name: thaw(build_tool_catalog().require(name).schema)['function']}
    p.model_visible_tools = {**p.content_visible_tools, DISCOVER: {'name': DISCOVER}}
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    read = call(name, args, 'read')
    calls = [call(DISCOVER, {'query': name}, 'lookup'), read]
    if reverse:
        calls.reverse()
    decisions = []
    decide = ToolPolicy.decide

    def trace(self, tool, *args, **kwargs):
        decisions.append(tool)
        return decide(self, tool, *args, **kwargs)

    monkeypatch.setattr(ToolPolicy, 'decide', trace)
    search = AsyncMock(return_value=SearchResponse(answer='fixture result'))
    monkeypatch.setattr('services.agent.web_search.service.search_web', search)
    root = Path(FileExecutor(str(setup[1]), q.user_id, None).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / '报告.csv').write_text('test')
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    await execute(r, p, h, q, calls)
    receipts = {m['tool_call_id']: m['content'] for m in p.messages if m['role'] == 'tool'}
    text = receipts['read'][0]['text']
    if name == 'web_search':
        assert decisions.count(name) == 2
        search.assert_awaited_once()
        assert 'fixture result' in text
    else:
        search.assert_not_awaited()
        assert '报告.csv' in text
    assert json.loads(receipts['lookup'])['status'] == 'ready'
    assert list(receipts) == [c['id'] for c in calls]
    assert len(p.messages) == 5
    assert h._execute_tool_calls.await_args.args[0] == [read]


def mixed(monkeypatch, save=None):
    from tests.test_chat_tool_argument_repairs import setup as repair_case
    r, p, h, q = repair_case(save)
    from services.tools.model_contracts import model_parameters
    web = p.content_visible_tools['web_search']
    p.content_visible_tools['web_search'] = {**web, 'parameters': model_parameters('web_search', web['parameters'])}
    p.content_controls_available = True
    p.model_visible_tools = {**p.content_visible_tools, DISCOVER: {'name': DISCOVER}}
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    return r, p, h, q


@pytest.mark.parametrize('query,status', [('搜索网页', 'ready'), ('zzzqqq', 'no_match')])
async def test_mixed_feedback(monkeypatch, query, status):
    from unittest.mock import Mock
    from services.handlers.chat import content_tools
    normalize = Mock(wraps=content_tools.discovery_key)
    monkeypatch.setattr(content_tools, 'discovery_key', normalize)
    from services.handlers.chat import tool_argument_repairs as repairs
    from tests.test_chat_tool_argument_repairs import error_code
    r, p, h, q = mixed(monkeypatch)
    a = call('web_search', {'query': '天气'}, 'a')
    b = call('web_search', {'query': '气温'}, 'b')
    calls = [a, call(DISCOVER, {'query': query}, 'lookup'),
             call('web_search', {'query': '   '}, 'bad'), b]
    await execute(r, p, h, q, calls)
    normalize.assert_called_once_with(query)
    assert h._execute_tool_calls.await_args.args[0] == [a, b]
    assert error_code(p.messages, 'bad') == repairs.INVALID
    assert 'query' in p.messages[-2]['content']
    assert [m['tool_call_id'] for m in p.messages[-4:]] == ['a', 'lookup', 'bad', 'b']
    assert json.loads(p.messages[-3]['content'])['status'] == status


@pytest.mark.parametrize('name', ['activate_skill', 'file_delete', 'generate_image',
                                  'resolve_request_target', 'update_task_plan', 'agent_reach'])
async def test_barrier(monkeypatch, name):
    r, p, h, q = mixed(monkeypatch)
    await execute(r, p, h, q, [call(DISCOVER, {'query': 'web_search'}, 'd'),
        call(name, {}, 'other'), call('web_search', {'query': '天气'}, 'a')])
    h._execute_tool_calls.assert_not_awaited()
    assert 'CHAT_CONTENT_CONTROL_BARRIER' in p.messages[-1]['content']


async def test_next_turn(monkeypatch):
    r, p, h, q = mixed(monkeypatch)
    web = p.model_visible_tools.pop('web_search')
    p.content_visible_tools = {}
    read = call('web_search', {'query': '天气'}, 'a')
    await execute(r, p, h, q, [call(DISCOVER, {'query': '搜索网页'}, 'd'), read])
    h._execute_tool_calls.assert_not_awaited()
    assert 'check_next_turn' in p.messages[-2]['content']
    assert 'CHAT_CONTENT_CONTROL_BARRIER' in p.messages[-1]['content']
    p.model_visible_tools['web_search'] = web
    p.content_visible_tools['web_search'] = web
    await execute(r, p, h, q, [call(DISCOVER, {'query': 'web_search'}, 'd2'),
        call('web_search', {'query': '${d2.tools}'}, 'dependent'), dict(read, id='b')])
    assert [c['id'] for c in h._execute_tool_calls.await_args.args[0]] == ['b']
    assert 'CHAT_CONTENT_CONTROL_BARRIER' in p.messages[-2]['content']


async def test_recovery(monkeypatch):
    import copy
    from services.handlers.chat.execution_engine import _execute_tools, StreamTotals
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.task_execution.pending_batch import pending_calls, recover_pending_batch

    snapshots = []

    async def save(point, payload):
        snapshots.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}

    r, p, h, q = mixed(monkeypatch, save)
    h._execute_tool_calls.side_effect = ConnectionError
    read = call('web_search', {'query': '天气'}, 'a')
    with pytest.raises(ConnectionError):
        await execute(r, p, h, q, [read, call(DISCOVER, {'query': '搜索网页'}, 'd'),
                                   call('web_search', {'query': ''}, 'bad')])
    checkpoint = snapshots[-1]
    assert pending_calls(checkpoint['messages'])[0] == (read,)
    restored, p, h, _ = mixed(monkeypatch, save)
    restored.task_id, restored.turn_id = r.task_id, r.turn_id
    restored.conversation_id = r.conversation_id
    restored.checkpoint_base = copy.deepcopy(checkpoint)
    p.messages = copy.deepcopy(checkpoint['messages'])
    await recover_pending_batch(prepared=p, runtime=restored, request=q, handler=h,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=checkpoint['content_blocks'],
        cancellation_event=restored.cancellation_event, model_round=1, execute_tools=_execute_tools,
        repeated_tool_call_guard=None)
    assert h._execute_tool_calls.await_args.kwargs['recovery_only']
    assert h._execute_tool_calls.await_args.args[0] == [read]
    assert [m['tool_call_id'] for m in p.messages if m['role'] == 'tool'] == ['a', 'd', 'bad']
    assert not pending_calls(snapshots[-1]['messages'])[0]


async def test_provider_reference_and_literal_queries(monkeypatch):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.test_content_objects import run_content_loop

    r, p, h, q = mixed(monkeypatch)
    queries = ['find_available_tools 函数使用说明', 'Django 模板 {{ title }} 语法', '${provider.tools[0].name}']
    rounds = []

    async def stream(**kwargs):
        rounds.append({t['function']['name'] for t in kwargs['tools']})
        if len(rounds) == 1:
            assert {DISCOVER, 'web_search'} <= rounds[0]
            calls = [(DISCOVER, 'provider', 'web_search')] + [
                ('web_search', f's-{i}', query) for i, query in enumerate(queries)]
            yield StreamChunk(tool_calls=[ToolCallDelta(index=i, id=key, name=name,
                arguments_delta=json.dumps({'query': query})) for i, (name, key, query) in enumerate(calls)])
            yield StreamChunk(finish_reason='tool_calls', prompt_tokens=11, completion_tokens=7)
        else:
            yield StreamChunk(content='查询完成。', finish_reason='stop', prompt_tokens=5, completion_tokens=3)

    _, _, totals = await run_content_loop(r, p, h, q, stream)
    assert len(rounds) == 2
    assert totals.usage['prompt_tokens'] == 16 and totals.usage['completion_tokens'] == 10
    sent = h._execute_tool_calls.await_args.args[0]
    assert [json.loads(c['arguments'])['query'] for c in sent] == queries[:2]
    assistant, = [m for m in p.messages if m.get('tool_calls')]
    receipts = [m for m in p.messages if m.get('role') == 'tool']
    assert [m['tool_call_id'] for m in receipts] == [c['id'] for c in assistant['tool_calls']]
    assert 'CHAT_CONTENT_CONTROL_BARRIER' in receipts[-1]['content']


@pytest.mark.parametrize('revoked', [False, True])
async def test_malformed_read_respects_scope_before_feedback(monkeypatch, revoked):
    from services.handlers.chat import tool_argument_repairs as repairs
    from tests.test_chat_tool_argument_repairs import error_code

    r, p, h, q = mixed(monkeypatch)
    if revoked:
        monkeypatch.setattr('services.tools.runtime_context._check_identity', Mock(side_effect=PermissionError('membership_revoked')))
    bad = {'name': 'web_search', 'arguments': '{"query":', 'id': 'bad'}
    read = call('web_search', {'query': '天气'}, 'valid')
    await execute(r, p, h, q, [bad, call(DISCOVER, {'query': 'web_search'}, 'd'), read])
    if revoked:
        h._execute_tool_calls.assert_not_awaited()
        assert error_code(p.messages, 'bad') == 'CHAT_CONTENT_CONTROL_BARRIER'
        assert 'parameters' not in p.messages[-3]['content']
    else:
        assert h._execute_tool_calls.await_args.args[0] == [read]
        assert error_code(p.messages, 'bad') == repairs.INVALID


@pytest.mark.parametrize('revoked', [False, True])
async def test_loop_rechecks_discovered_offer(monkeypatch, revoked):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.test_content_objects import run_content_loop

    r, p, h, q = mixed(monkeypatch)
    p.core_tools = [t for t in p.core_tools if t['function']['name'] != 'web_search']
    rounds = []

    async def stream(**kwargs):
        rounds.append({t['function']['name'] for t in kwargs['tools']})
        if len(rounds) == 1:
            assert 'web_search' not in rounds[0]
            yield StreamChunk(tool_calls=[
                ToolCallDelta(index=0, id='d', name=DISCOVER, arguments_delta='{"query":"搜索网页"}'),
                ToolCallDelta(index=1, id='w', name='web_search', arguments_delta='{"query":"天气"}'),
                ToolCallDelta(index=2, id='f', name='file_search', arguments_delta='{"keyword":"报告"}')])
            yield StreamChunk(finish_reason='tool_calls')
        else:
            yield StreamChunk(content='查询完成。', finish_reason='stop')

    dispatch = h._execute_tool_calls.side_effect

    async def read(calls, *args, **kwargs):
        if revoked:
            monkeypatch.setattr('services.tools.runtime_context._check_identity',
                                Mock(side_effect=PermissionError('membership_revoked')))
        return await dispatch(calls, *args, **kwargs)

    h._execute_tool_calls.side_effect = read
    await run_content_loop(r, p, h, q, stream)
    assert [c['name'] for c in h._execute_tool_calls.await_args.args[0]] == ['file_search']
    assert ('web_search' in rounds[1]) is not revoked


@pytest.mark.parametrize('provider', ['report', 'lookupA'])
async def test_literal_files_and_lookup_paths(setup, monkeypatch, provider):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.test_content_objects import run_content_loop

    r, p, h, q = mixed(monkeypatch)
    root = Path(FileExecutor(str(setup[1]), q.user_id, None).workspace_root)
    files = ['find_available_tools.py', 'report.csv']
    for filename in files:
        (root / filename).write_text('test')
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    paths = [provider + '.tools[0].name', DISCOVER + '.tools[0].name']

    async def stream(**kwargs):
        if not any(m.get('tool_calls') for m in p.messages):
            yield StreamChunk(tool_calls=[
                ToolCallDelta(index=0, id=provider, name=DISCOVER, arguments_delta='{"query":"file_search"}'),
                *(ToolCallDelta(index=i, id=f'f{i}', name='file_search',
                    arguments_delta=json.dumps({'keyword': term})) for i, term in enumerate(files + paths, 1))])
            yield StreamChunk(finish_reason='tool_calls')
        else:
            yield StreamChunk(content='查询完成。', finish_reason='stop')

    await run_content_loop(r, p, h, q, stream)
    sent = h._execute_tool_calls.await_args.args[0]
    assert [json.loads(c['arguments'])['keyword'] for c in sent] == files
    receipts = [m['content'] for m in p.messages if m.get('role') == 'tool']
    assert len(receipts) == 5
    for filename, output in zip(files, receipts[1:3]):
        assert filename in str(output)
    assert all('CHAT_CONTENT_CONTROL_BARRIER' in output for output in receipts[-2:])


@pytest.mark.parametrize('with_read', [False, True])
async def test_exact_discovery_matches_wire_definition(monkeypatch, with_read):
    from copy import deepcopy
    from uuid import uuid4
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import request_resolution as rr
    from tests.test_content_objects import run_content_loop

    r, p, h, q = mixed(monkeypatch)
    r.checkpoint_base[rr.CONTEXT] = {
        'input_message_id': str(uuid4()), 'requests': [], 'image_reference_version': 1}
    p.core_tools = [build_tool_catalog().require(name).to_schema()
                    for name in ('generate_image', 'web_search', 'file_search')]
    offers = []

    async def stream(**kwargs):
        if not offers:
            offers.append(deepcopy(next(t['function'] for t in kwargs['tools']
                                        if t['function']['name'] == 'generate_image')))
            calls = [ToolCallDelta(index=0, id='lookup', name=DISCOVER,
                                   arguments_delta='{"query":"generate_image"}')]
            if with_read:
                calls.append(ToolCallDelta(index=1, id='read', name='file_search',
                                           arguments_delta='{"keyword":"报告"}'))
            yield StreamChunk(tool_calls=calls)
            yield StreamChunk(finish_reason='tool_calls')
        else:
            receipt = next(m for m in kwargs['messages'] if m.get('role') == 'tool')
            assert json.loads(receipt['content']) == {'ok': True, 'status': 'ready', 'tools': offers}
            yield StreamChunk(content='查询完成。', finish_reason='stop')

    await run_content_loop(r, p, h, q, stream)
    assert h._execute_tool_calls.await_count == int(with_read)


async def test_empty_final_offer_does_not_restore_internal_definition(monkeypatch):
    r, p, h, q = mixed(monkeypatch)
    p.model_visible_tools = {}
    await execute(r, p, h, q, [call(DISCOVER, {'query': 'web_search'}, 'd')])
    receipt = json.loads(p.messages[-1]['content'])
    assert receipt['status'] != 'ready'
    assert all('parameters' not in tool for tool in receipt['tools'])


def test_direct_discovery_query_boundaries():
    from services.handlers.chat.content_tools import discover
    from tests.test_tool_policy import context

    ctx = context()
    for invalid in ('', '   ', None, 1, 'x' * 161):
        with pytest.raises(ValueError, match='CHAT_TOOL_QUERY_INVALID'):
            discover(ctx, invalid)
    registry = build_tool_catalog()
    web = registry.require('web_search')
    expected = discover(ctx, 'web_search')
    assert expected and expected == discover(ctx, ' WEB_search ') == discover(ctx, web.capability.upper())
    assert discover(ctx, ' WEB_UNKNOWN ') == []
    assert discover(ctx, ' WEB_SEARCH ', blocked={'web_search'}) == []
    assert discover(ctx, 'ß' * 160) == []
    assert isinstance(discover(ctx, 'x'), list)


@pytest.mark.parametrize('after_read', [False, True])
async def test_pending_saved_revision_keeps_independent_file_search(setup, monkeypatch, after_read):
    from tests.test_saved_revision_workflow import customer_case, tools_for
    from tests.test_content_revision_contract import read
    from services.handlers.chat import content_tools

    r, p, h, q, row = await customer_case(size={'resolution': '2K'})
    if after_read:
        monkeypatch.setattr(content_tools, 'check_source_scope', lambda *args: None)
        identity = h.db
        receipt = await read(r, p, h, q, row, 3)
        h.db = identity
        assert receipt['ok']
    p.content_visible_tools = tools_for(r, q)
    assert 'generate_image' not in p.content_visible_tools
    p.content_visible_tools['file_search'] = thaw(build_tool_catalog().require('file_search').schema)['function']
    p.model_visible_tools = {**p.content_visible_tools, DISCOVER: {'name': DISCOVER}}
    root = Path(FileExecutor(str(setup[1]), q.user_id, None).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / '报告.csv').write_text('test')
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    search = call('file_search', {'keyword': '报告'}, 'independent')
    await execute(r, p, h, q, [call(DISCOVER, {'query': 'generate_image'}, 'pending'), search])
    receipts = {m['tool_call_id']: m['content'] for m in p.messages if m['role'] == 'tool'}
    assert json.loads(receipts['pending']).get('status') == 'revision_before_execution', receipts['pending']
    assert '报告.csv' in receipts['independent'][0]['text']
    h._execute_tool_calls.assert_awaited_once()
    dispatched, = h._execute_tool_calls.await_args.args[0]
    assert (dispatched['name'], dispatched['id']) == ('file_search', 'independent')
    assert json.loads(dispatched['arguments']) == {'keyword': '报告'}


@pytest.mark.parametrize('fault', ['omit', 'grant'])
async def test_discovery_across_actual_requests(setup, monkeypatch, fault):
    """A new candidate is eligible only at the next sample and only while authorized."""
    import asyncio
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_consumed_dispatch import paired, sampling_session

    async def run(damage=None, *, revoke=False):
        r, p, h, q = mixed(monkeypatch)
        r.wait_for_command = asyncio.Event().wait
        p.core_tools = [build_tool_catalog().require('file_search').to_schema()]
        root = Path(FileExecutor(str(setup[1]), q.user_id, None).workspace_root)
        (root / 'report-40.csv').write_text('test')
        harness = ChatHarness(h.db, org_id=None)
        harness._workspace_user_id = q.user_id
        bind_workspace(p, harness, q)
        wire = []
        calls = [('d', DISCOVER, {'query': 'web_search'}), ('w', 'web_search', {'query': 'news'}),
                 ('f', 'file_search', {'keyword': 'report-40'})]
        session = sampling_session(calls, wire, 'ordinary')
        p.model_gateway, p.stream_kwargs = session, {}
        prepare = session.request.retry_policy.prepare_stream

        def outgoing(model, kwargs):
            options = prepare(model, kwargs)
            tools = options['tools']
            if not wire and damage == 'omit':
                tools.remove(next(t for t in tools if t['function']['name'] == 'file_search'))
            if len(wire) == 1 and damage == 'grant':
                tools.append(build_tool_catalog().require('web_search').to_schema())
            return options

        async def dispatch(batch, *args, **kwargs):
            results = await harness._execute_tool_calls(batch, *args, **kwargs)
            if revoke:
                patch.setattr('services.tools.runtime_context._check_identity',
                              Mock(side_effect=PermissionError('membership_revoked')))
            return results

        h._execute_tool_calls = AsyncMock(side_effect=dispatch)
        session.request.retry_policy.prepare_stream = outgoing
        with monkeypatch.context() as patch:
            search = AsyncMock(return_value=SearchResponse(answer='unexpected'))
            patch.setattr('services.agent.web_search.service.search_web', search)
            try:
                await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                                sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[], runtime=r)
            finally:
                await session.close()
        search.assert_not_awaited()
        first, second = wire
        names = [t['function']['name'] for t in first['tools']]
        assert names.count('file_search') == 1, 'request omitted file_search'
        assert DISCOVER in names and 'web_search' not in names
        batch, = h._execute_tool_calls.await_args_list
        assert [c['name'] for c in batch.args[0]] == ['file_search']
        receipts = paired(second['messages'])
        assert len(receipts) == 3
        by_name = {c['function']['name']: receipts[c['id']] for m in second['messages']
                   for c in m.get('tool_calls', [])}
        assert 'report-40.csv' in str(by_name['file_search'])
        denied = str(by_name['web_search'])
        assert 'CHAT_CONTENT_CONTROL_BARRIER' in denied or 'TOOL_NOT_OFFERED' in denied
        assert 'check_next_turn' in str(by_name[DISCOVER])
        offered = [t['function']['name'] for t in second['tools']]
        assert offered.count('web_search') == int(not revoke), 'candidate grant web_search'

    revoke = fault == 'grant'
    await run(revoke=revoke)
    expected = 'candidate grant web_search' if revoke else 'request omitted file_search'
    with pytest.raises(AssertionError, match=expected):
        await run(fault, revoke=revoke)
    await run(revoke=revoke)
