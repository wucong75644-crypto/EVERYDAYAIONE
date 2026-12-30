import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.agent.execution_budget import ExecutionBudget
from services.handlers.chat.content_tools import DISCOVER
from services.tools import runtime_context
from tests.test_content_objects import run_content_loop
from tests.test_model_directed_loop import case
from tests.test_file_target_execution import fixture


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['empty', 'denied', 'changed', 'same', 'alternating', 'pair'])
async def test_observed_progress(monkeypatch, kind):
    snapshots = []

    async def save(point, payload):
        snapshots.append(payload)
        return {'outcome': 'saved'}

    r, p, h, q = case(save)
    p.budget = ExecutionBudget()
    if kind == 'denied':
        p.initial_request_limit = 'explain'
        p.execution_context = replace(p.execution_context, action_limit='explain')
    identity = Mock(wraps=runtime_context._check_identity)
    reads = Mock(wraps=runtime_context._read_permissions)
    monkeypatch.setattr(runtime_context, '_check_identity', identity)
    monkeypatch.setattr(runtime_context, '_read_permissions', reads)
    seen = []

    async def stream(**kwargs):
        index = len(seen)
        name = DISCOVER
        args = {'query': f'zzzz{index}'}
        if kind in ('same', 'alternating', 'pair'):
            args = {'query': 'zzzz' + str(index % 2 if kind == 'alternating' else 0)}
        if kind == 'denied':
            name = 'file_analyze' if index < 13 else 'code_execute'
            args = {'path': 'a.csv', 'question': str(index)}
        if kind == 'changed' and index == 2:
            args = {'query': 'web_search'}
        if kind == 'changed' and index == 3:
            yield StreamChunk(content='结束', finish_reason='stop')
            return
        seen.append((index, name, len(kwargs['tools']), identity.call_count, reads.call_count))
        calls = [ToolCallDelta(index=0, id=f'id{index}', name=name, arguments_delta=json.dumps(args))]
        if kind == 'pair':
            calls.append(ToolCallDelta(index=1, id=f'sibling{index}', name=name,
                                       arguments_delta=json.dumps({'query': 'zzzyyyy'})))
        yield StreamChunk(tool_calls=calls)
        yield StreamChunk(finish_reason='tool_calls')

    await run_content_loop(r, p, h, q, stream)
    receipts = [m['content'] for m in p.messages if m['role'] == 'tool']
    print(kind, seen, 'identity', identity.call_count, 'permissions', reads.call_count, len(receipts))
    if kind in ('empty', 'denied'):
        assert len(seen) == 14 and not p.progress_stop_reason
        return
    assert len(seen) < 14
    width = 2 if kind == 'pair' else 1
    assert len(receipts) == len(seen) * width and len(seen) > 1
    if kind == 'changed':
        assert len(seen) == 3 and not getattr(p, 'progress_stop_reason', '')
    else:
        assert p.progress_stop_reason
        assert len(seen) == (6 if kind == 'alternating' else 3)
        assert json.loads(receipts[-1-width])['progress'] == 'unchanged'
        from services.handlers.chat.execution_engine import _RepeatedToolCallGuard
        from services.task_execution.request_window import input_revision
        replay = next(row for row in reversed(snapshots) if 'repeated_tool_call_guard' in row)
        guard = _RepeatedToolCallGuard.from_replay_context(replay)
        revision = input_revision(r, q)
        assert await guard.stop_reason(revision, r, h, p) == p.progress_stop_reason
        assert not await guard.stop_reason('new input', r, h, p)
        p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
        assert not await guard.stop_reason(revision, r, h, p)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_locate_then_repeated_refusal(monkeypatch):
    from unittest.mock import AsyncMock
    from services.handlers.chat import execution_engine as engine
    from services.tools import build_legacy_catalog
    from services.task_execution.request_window import input_revision

    r, p, h, q = case()
    p.budget = ExecutionBudget(max_turns=16)
    p.initial_request_limit = 'read'
    p.execution_context = replace(p.execution_context, action_limit='read', feature_flags={
        **p.execution_context.feature_flags, 'file_workspace_enabled': True})
    p.core_tools.append(build_legacy_catalog().require('file_search').to_schema())
    identity = Mock(wraps=runtime_context._check_identity)
    reads = Mock(wraps=runtime_context._read_permissions)
    monkeypatch.setattr(runtime_context, '_check_identity', identity)
    monkeypatch.setattr(runtime_context, '_read_permissions', reads)
    monkeypatch.setattr(engine, 'compact_tool_context', AsyncMock())
    seen = []
    started = []

    async def stream(**kwargs):
        index = len(seen)
        if index == 0:
            name, args = 'file_search', {'keyword': '样本'}
        elif index <= 13:
            name, args = 'file_analyze', {'file_id': 'fid_8329eaf0', 'question': str(index)}
        else:
            name, args = 'code_execute', {'code': 'print(1)'}
        seen.append([index, input_revision(r, q), sorted(t['function']['name'] for t in kwargs['tools']),
                     name, list(started), identity.call_count, reads.call_count])
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'id{index}', name=name,
                          arguments_delta=json.dumps(args))])
        yield StreamChunk(finish_reason='tool_calls')

    async def isolate(batch, *args, **kwargs):
        raw, = batch
        started.append(raw['name'])
        return [(raw, '样本.csv fid_8329eaf0', False, '样本.csv fid_8329eaf0')]

    h._execute_tool_calls.side_effect = isolate
    sink, blocks, totals = await run_content_loop(r, p, h, q, stream)
    synthesis = AsyncMock(return_value='隔离收尾')
    monkeypatch.setattr('services.agent.stop_policy.synthesize_wrap_up', synthesis)
    await engine._apply_budget_stop(p, totals, blocks, sink, runtime=r, request=q)
    receipts = [m['content'] for m in p.messages if m['role'] == 'tool']
    print('R18', json.dumps(seen), 'identity', identity.call_count, 'permissions', reads.call_count,
          'wrap', synthesis.await_count, 'started', started, 'receipts', len(receipts))
    assert started == ['file_search']
    assert len(seen) == len(receipts) == 15
    assert all('REQUEST_ACTION_RESTRICTED' in str(row) for row in receipts[1:])
    assert not p.progress_stop_reason and p.budget.stop_reason
    assert synthesis.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('supplement', [True, False])
@pytest.mark.parametrize('early', [True, False])
async def test_wrap_usage_survives_discarded_text(supplement, early):
    from services.handlers.chat.execution_engine import _apply_budget_stop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals

    r, p, _, q = case()
    p.progress_stop_reason = '查找未有进展' if early else ''
    p.budget = ExecutionBudget(max_turns=10 if early else 1)
    totals = StreamTotals(usage={'prompt_tokens': 31, 'completion_tokens': 4})
    blocks = []

    async def stream(**kwargs):
        assert kwargs['tools'] is None and not kwargs['enable_builtin_tools']
        yield StreamChunk(content='原收尾正文')
        if supplement:
            r._steer_messages.append('新输入')
        yield StreamChunk(prompt_tokens=23, completion_tokens=5, cached_tokens=11,
                          cache_creation_input_tokens=2, finish_reason='stop', credits_consumed=1.25)

    p.adapter.stream_chat = stream
    await _apply_budget_stop(p, totals, blocks, CollectingExecutionSink(), runtime=r, request=q)
    assert totals.usage == {'prompt_tokens': 54, 'completion_tokens': 9, 'cached_tokens': 11,
                            'cache_creation_input_tokens': 2, 'api_credits': 1.25}
    assert totals.last_finish_reason == 'stop'
    assert ('原收尾正文' in totals.text) is not supplement
    if supplement:
        assert '尚未处理' in totals.text
        assert ('预算已用完' in totals.text) is not early


@pytest.mark.asyncio
@pytest.mark.parametrize('restore', [True, False])
@pytest.mark.parametrize('reopen', ['ordinary_steer', 'restore_permission', 'unchanged'])
async def test_terminal_scope_rechecked_before_model(restore, reopen):
    from services.handlers.chat.execution_engine import _RepeatedToolCallGuard, _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from services.task_execution.request_window import input_revision
    from services.handlers.chat.tool_loop import current_tool_context
    from services.tools import build_legacy_catalog
    from tests.test_model_directed_loop import call
    from tests.tool_runtime_support import sampled_stream

    snapshots = []

    async def save(point, payload):
        snapshots.append(payload)
        return {'outcome': 'saved'}

    r, p, h, q = case(save)
    p.stream_kwargs = {}
    p.budget = ExecutionBudget()
    p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
    scope = await current_tool_context(h, p, build_legacy_catalog())
    guard = _RepeatedToolCallGuard()
    revision = input_revision(r, q)
    for index in range(3):
        guard.observe([call(DISCOVER, {'query': 'same'}, str(index))], input_revision=revision, exploring=True)
        guard.observe_result(r, scope, None, ('empty', []))
    if restore:
        guard = guard.from_replay_context({'repeated_tool_call_guard': guard.replay_state()})
    if reopen == 'ordinary_steer':
        assert r.task_user_changes is None
        r._steer_messages.append('新上传了表格')
    if reopen == 'restore_permission':
        p.execution_context = replace(p.execution_context, authorized_tool_names=None)
    seen = []

    async def stream(**kwargs):
        seen.append({t['function']['name'] for t in kwargs['tools']})
        yield StreamChunk(content='继续', finish_reason='stop')

    p.adapter.stream_chat = sampled_stream(stream)
    await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                    sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[], runtime=r,
                    repeated_tool_call_guard=guard)
    assert bool(p.progress_stop_reason) == (reopen == 'unchanged')
    assert len(seen) == int(reopen != 'unchanged')
    if reopen == 'restore_permission':
        assert 'web_search' in seen[0]
    if reopen == 'ordinary_steer':
        delivered = [row for row in snapshots if any(m.get('content') == '新上传了表格'
                                                      for m in row['messages'])]
        assert delivered and not delivered[0].get('repeated_tool_call_guard')



@pytest.mark.asyncio
@pytest.mark.parametrize('supplement', [True, False])
@pytest.mark.parametrize('initial_limit', [None, 'read'])
async def test_resource_stop_transfers_once_before_steer(fixture, monkeypatch, supplement, initial_limit):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from services.handlers.chat import execution_engine as engine
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_resource_progress import empty, model_call
    from tests.test_tool_production_integration import actor_harness, InvocationStore

    executor, _, create = fixture
    empty(executor)
    executor.conversation_id, executor.task_id = 'c1', 'task1'
    create('bad.pdf')
    handler = actor_harness(InvocationStore())
    handler._resource_manifest = executor.resource_manifest
    handler._tool_executor = executor
    handler._tool_executor_scope = ('task1', 'c1', 'u1', 'o1')
    prepared = SimpleNamespace(
        execution_context=executor.tool_runtime.context(), budget=ExecutionBudget(max_turns=8),
        core_tools=executor.tool_runtime.advertised(), messages=[],
        tool_context=SimpleNamespace(discovered_tools=set(), build_context_prompt=lambda: '',
                                     update_from_batch=lambda *_: None),
        permission=SimpleNamespace(mode=SimpleNamespace(value='auto'), need_exit_attachment=False,
                                   get_reminder=lambda _: ''))
    assert prepared.execution_context.action_limit is None
    prepared.initial_request_limit = initial_limit
    seen = []

    async def model(*args, **kwargs):
        seen.append(len(seen))
        if len(seen) == 4:
            return '完成', '', [], set()
        path = ('missing.csv' if initial_limit else 'bad.pdf') if len(seen) <= 2 else 'new.csv'
        tool = 'file_search' if initial_limit else 'file_analyze'
        return '', '', [model_call(path, len(seen), tool)], set()

    def steer():
        if supplement and len(seen) == 2:
            create('new.csv')
            return '请看新上传的表格'

    monkeypatch.setattr(engine, '_read_turn', model)
    monkeypatch.setattr(engine, 'compact_tool_context', AsyncMock())
    sink = SimpleNamespace(on_tool_calls=AsyncMock(), on_tool_result=AsyncMock(), on_block=AsyncMock(),
                           on_block_update=AsyncMock(), on_text=AsyncMock())
    handler._execution_sink = sink
    request = engine.ChatExecutionRequest(content=[], user_id='u1', conversation_id='c1',
        task_id='task1', message_id='m1', model_id='mock', context_anchor=None, steer_reader=steer)
    await engine._run_loop(handler=handler, request=request, prepared=prepared,
        cancellation_event=asyncio.Event(), sink=sink, totals=StreamTotals(), blocks=[], runtime=None)
    assert len(seen) == 4
    assert not prepared.progress_stop_reason
    if initial_limit:
        assert any('new.csv' in str(m) for m in prepared.messages if m['role'] == 'tool')
    else:
        assert executor._handlers['file_analyze'].await_count == int(supplement)
    assert not executor.tool_runtime.resource_stop_reason

@pytest.mark.asyncio
async def test_host_only_denial_without_actor_checkpoint():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _execute_tools
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from tests.test_model_directed_loop import call

    r, p, h, q = case()
    p.initial_request_limit = 'read'
    p.execution_context = replace(p.execution_context, feature_flags={'file_workspace_enabled': True})
    offer = SimpleNamespace(functions={'file_search': {}}, hosted=(), target=None)
    await _execute_tools(runtime=None, prepared=p, handler=h, request=q, calls=[
        call('file_analyze', {'file_id': 'fid_8329eaf0'}, 'file')], blocks=[],
        turn=0, turn_text='', next_model_round=1, previewed_call_ids=set(), model_offer=offer,
        cancellation_event=r.cancellation_event, sink=CollectingExecutionSink())
    assert 'REQUEST_ACTION_RESTRICTED' in str(p.messages[-1]['content'])
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('change', ['version', 'input', 'receipt', 'revision', 'permission',
                                     'history_changed', 'discard_rejected_batch', 'opaque'])
def test_progress_breaks_repeated_cycle(change):
    from services.handlers.chat.execution_engine import _RepeatedToolCallGuard
    from tests.test_model_directed_loop import call

    r, p, _, _ = case()
    guard = _RepeatedToolCallGuard()
    scope = p.execution_context
    for index in range(3):
        changed = index == 2
        if changed and change in ('history_changed', 'discard_rejected_batch'):
            getattr(guard, change)()
        if changed and change == 'version':
            scope = replace(scope, resource_versions={'files': ['new']})
        if changed and change == 'permission':
            scope = replace(scope, authorized_tool_names=frozenset())
        args = {'expected_revision': int(changed and change == 'revision')}
        guard.observe([call('read_task_result', args, str(index))],
                      input_revision='new' if changed and change == 'input' else 'old', exploring=True)
        evidence = ['new'] if changed and change == 'receipt' else []
        if changed and change == 'opaque':
            evidence.append(object())
        result = guard.observe_result(r, scope, None, ('read', evidence))
        assert result != 'stop'
        if index == 1:
            assert result == 'nudge'
            guard = guard.from_replay_context({'repeated_tool_call_guard': guard.replay_state()})
    assert 'stop_code' not in guard.replay_state()


@pytest.mark.parametrize('damage', [None, 'old', 'missing_scope', 'bad_observation'])
def test_only_verified_cycle_restores_stop(damage):
    from services.handlers.chat.execution_engine import _RepeatedToolCallGuard
    from tests.test_model_directed_loop import call

    runtime, p, _, _ = case()
    guard = _RepeatedToolCallGuard()
    for index in range(3):
        guard.observe([call(DISCOVER, {'query': 'x'}, str(index))], input_revision='r', exploring=True)
        assert guard.observe_result(runtime, p.execution_context, None, ('empty', [])) == (
            'continue', 'nudge', 'stop')[index]
        state = json.loads(json.dumps(guard.replay_state()))
        if index == 2:
            if damage == 'missing_scope':
                state.pop('stop_scope')
            elif damage == 'old':
                state.pop('observations')
            elif damage == 'bad_observation':
                state['observations'][0] = {}
        guard = guard.from_replay_context({'repeated_tool_call_guard': state})
    assert ('stop_code' in guard.replay_state()) == (damage is None)


@pytest.mark.parametrize('status', ['confirmation_required', 'uncertain'])
def test_confirmation_or_uncertain_never_becomes_read_feedback(status):
    from types import SimpleNamespace
    from services.handlers.chat import tool_progress
    from services.tools.result import ToolResult
    from tests.test_model_directed_loop import call

    result = Mock(spec=ToolResult, status=status, execution=SimpleNamespace(
        status='uncertain' if status == 'uncertain' else 'not_started'))
    batch = [(call('file_search', {}, 'id'), result, True, '')]
    assert not tool_progress.independent_reads(batch)
    assert tool_progress.resource_result(batch) is None
