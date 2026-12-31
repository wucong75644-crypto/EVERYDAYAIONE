"""Chat progress counterexamples using real resource resolution and isolated IO."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.agent.execution_budget import ExecutionBudget
from services.handlers.chat import execution_engine as engine
from services.handlers.chat.stream_session import StreamTotals
from tests.test_file_target_execution import fixture
from tests.test_resource_progress import empty, model_call
from tests.test_tool_production_integration import actor_harness, InvocationStore


@pytest.mark.parametrize('mode', ['reroute', 'mixed', 'limited', 'appears', 'updated', 'unchanged'])
async def test_resource_progress_after_denial(fixture, monkeypatch, mode):
    executor, _, create = fixture
    empty(executor)
    executor.conversation_id, executor.task_id = 'c1', 'task1'
    create('valid.csv')
    if mode == 'updated':
        source = create('changing.csv')
    handler = actor_harness(InvocationStore())
    handler._resource_manifest = executor.resource_manifest
    if mode == 'limited':
        from tests.test_resource_scope_continuity import grant
        create('missing.csv')
        executor.resource_access_boundary = grant(paths=('valid.csv',))
        handler._resource_access_boundary = executor.resource_access_boundary
    handler._tool_executor = executor
    handler._tool_executor_scope = ('task1', 'c1', 'u1', 'o1')
    prepared = SimpleNamespace(
        execution_context=executor.tool_runtime.context(), budget=ExecutionBudget(max_turns=14),
        core_tools=executor.tool_runtime.advertised(), messages=[],
        tool_context=SimpleNamespace(discovered_tools=set(), build_context_prompt=lambda: '',
                                     update_from_batch=lambda *_: None),
        permission=SimpleNamespace(mode=SimpleNamespace(value='auto'), need_exit_attachment=False,
                                   get_reminder=lambda _: ''))
    sampled = []
    async def model(*args, **kwargs):
        index = len(sampled)
        sampled.append(index)
        if index >= 3 and mode != 'unchanged':
            return '完成', '', [], set()
        path = 'missing.csv'
        if mode == 'updated':
            path = 'changing.csv'
            source.write_text(f'v\n{index}\n')
        if index == 2:
            if mode == 'appears':
                create(path)
            if mode in ('mixed', 'reroute', 'limited'):
                path = 'valid.csv'
        batch = [model_call(path, index, 'file_search')]
        if mode == 'mixed' and index == 1:
            batch.append(model_call('valid.csv', 90, 'file_search'))
        return '', '', batch, set()

    monkeypatch.setattr(engine, '_read_turn', model)
    monkeypatch.setattr(engine, 'compact_tool_context', AsyncMock())
    sink = SimpleNamespace(on_tool_calls=AsyncMock(), on_tool_result=AsyncMock(), on_block=AsyncMock(),
                           on_block_update=AsyncMock(), on_text=AsyncMock())
    handler._execution_sink = sink
    request = engine.ChatExecutionRequest(content=[], user_id='u1', conversation_id='c1',
        task_id='task1', message_id='m1', model_id='mock', context_anchor=None)
    await engine._run_loop(handler=handler, request=request, prepared=prepared,
        cancellation_event=asyncio.Event(), sink=sink, totals=StreamTotals(), blocks=[], runtime=None)
    receipts = [m for m in prepared.messages if m['role'] == 'tool']
    if mode == 'limited':
        # Search hides out-of-scope hits as missing, unlike an action on a selected target.
        assert all('RESOURCE_NOT_FOUND' in str(row) and 'resource_ref:' not in str(row)
                   for row in receipts[:2])
    starts = executor._handlers['file_search'].await_count
    print(mode, 'samples', len(sampled), 'receipts', len(receipts), 'handler', starts)
    if mode == 'unchanged':
        assert len(sampled) < 13 and prepared.progress_stop_reason and not starts
    else:
        assert len(sampled) == 4 and not prepared.progress_stop_reason
        assert starts == (3 if mode == 'updated' else 1 + int(mode == 'mixed'))
        assert len(receipts) == 3 + int(mode == 'mixed')


def test_old_checkpoint_is_not_authority_to_stop_new_exploration():
    state = {'fingerprint': '0' * 64, 'consecutive_count': 2, 'input_revision': 'r',
             'stop_code': 'empty', 'stop_scope': '1' * 64}
    guard = engine._RepeatedToolCallGuard.from_replay_context({'repeated_tool_call_guard': state})
    assert 'stop_code' not in guard.replay_state()


@pytest.mark.parametrize('interrupted', [False, True])
async def test_wrap_up_preserves_prior_request_usage(interrupted):
    from services.adapters.types import StreamChunk
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from tests.test_model_directed_loop import case

    runtime, prepared, _, request = case()
    prepared.progress_stop_reason = '受阻'
    prepared.budget = ExecutionBudget()
    totals = StreamTotals(usage={'prompt_tokens': 13, 'completion_tokens': 3, 'api_credits': 2})

    async def stream(**kwargs):
        assert kwargs['tools'] is None and not kwargs['enable_builtin_tools']
        yield StreamChunk(credits_consumed=0.5)  # Same request, superseded by its final report.
        yield StreamChunk(content='隔离收尾', prompt_tokens=8, completion_tokens=4, credits_consumed=1.25)
        if interrupted:
            raise TimeoutError('offline')

    prepared.adapter.stream_chat = stream
    await engine._apply_budget_stop(prepared, totals, [], CollectingExecutionSink(),
                                    runtime=runtime, request=request)
    assert totals.usage == {'prompt_tokens': 21, 'completion_tokens': 7, 'api_credits': 3.25}
    assert ('隔离收尾' in totals.text) != interrupted


async def test_read_revision_is_live_evidence_only(fixture):
    from services.tools.result_payload import encode_result
    from tests.test_resource_progress import read

    executor, _, create = fixture
    empty(executor)
    file = create('data.csv')
    first = await read(executor, 'data.csv')
    same = await read(executor, 'data.csv')
    file.write_text('x\n2\n')
    changed = await read(executor, 'data.csv')
    assert first.resource_revision and first.resource_revision == same.resource_revision
    assert changed.resource_revision and changed.resource_revision != first.resource_revision
    assert changed.resource_revision not in str(encode_result(changed))
    assert (await read(executor, 'missing.csv')).resource_revision is None
