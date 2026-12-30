"""Host-derived facts survive the headless loop; audit and settlement remain distinct."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.adapters.types import StreamChunk
from services.agent.agent_result import AgentResult
from services.model_tool_offer import _snapshot
from services.scheduler.scheduled_task_workflow import ScheduledExecutionPolicy, completion_gate
from tests.test_tool_loop_parallel import _make_executor, _make_hook_ctx, _tc
from tests.tool_runtime_support import sampled_attempt


def gate(rows, *, allow=False, text='same'):
    policy = ScheduledExecutionPolicy.from_dict({
        'allowed_tools': ['web_search'], 'required_tools': ['web_search'], 'allow_empty_result': allow,
    }, timeout_sec=180)
    return completion_gate(result=SimpleNamespace(tool_outcomes=rows, is_llm_synthesis=True, text=text),
                           policy=policy)['passed']


@pytest.mark.parametrize('status,allow,expected', [
    ('empty', False, False), ('empty', True, True), ('partial', True, False), ('unknown', True, False),
    ('waiting', True, False), ('plan', True, False), ('timeout', True, False), ('error', True, False),
    ('not_started', True, False), ('success', False, True),
])
def test_scheduled_gate_cannot_promote_audit_status(status, allow, expected):
    row = dict(tool_name='web_search', status='success', business_status=status, dispatch='started')
    assert gate([row], allow=allow) is expected
    assert gate([row], allow=allow, text='原文引述「查询结果为空」') is expected


@pytest.mark.asyncio
async def test_builtin_events_bound_to_consumed_attempt_and_no_local_calls(monkeypatch):
    loop, ctx = _make_executor(), _make_hook_ctx()
    monkeypatch.setattr(loop, '_pre_turn_checks', AsyncMock(return_value=True))

    async def stream(**kwargs):
        for attempt_id, url in [('old', 'https://old.example.org'), ('new', 'https://new.example.org')]:
            attempt = sampled_attempt([])
            attempt.attempt_id = attempt_id
            attempt.tool_offer = _snapshot({'tools': [{'type': 'web_search'}]}, 'fixture', 'sdk_response', (0,))
            for status in ('searching', 'completed'):
                yield StreamChunk(attempt_context=attempt, builtin_tool_event=dict(
                    id='shared', name='web_search', status=status,
                    sources=[{'url': url, 'title': 'source'}, {'url': 'https://secret@internal.example'}]))
        yield StreamChunk(content='answer', attempt_context=attempt)

    loop.adapter.stream_chat = stream
    result = await loop.run([], [], [], ctx)
    assert 'old.example.org' not in result.text and 'new.example.org' in result.text
    assert not ctx.tools_called
    row, = result.tool_outcomes
    assert row['attempt_id'] == 'new' and row['origin'] == 'builtin'
    assert row['status'] == 'completed' and row['tool_call_id'] == 'shared'
    assert row['sources'] == ['https://new.example.org']
    assert not gate(result.tool_outcomes, allow=True)


@pytest.mark.asyncio
async def test_structured_mixed_results_preserve_proposal_order(monkeypatch):
    loop, ctx = _make_executor(), _make_hook_ctx()
    monkeypatch.setattr(loop, '_pre_turn_checks', AsyncMock(return_value=True))
    loop.consumed_attempt.attempt_id = 'attempt'
    calls = {0: _tc('good', 'local_shop_list'), 1: _tc('bad', 'local_shop_list', '{')}
    monkeypatch.setattr(loop, '_stream_one_turn', AsyncMock(side_effect=[
        (calls, '', 1, 1, 0), ({}, 'answer', 1, 1, 0)]))
    loop.executor.handler.return_value = AgentResult(summary='same', status='partial')
    result = await loop.run([], [], [], ctx)
    assert [(r['tool_call_id'], r['business_status'], r['attempt_id']) for r in result.tool_outcomes] == [
        ('good', 'partial', 'attempt'), ('bad', 'not_started', 'attempt')]
    loop.executor.handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_declared_hosted_tool_alone_does_not_supply_results():
    from services.agent.tool_loop_helpers import builtin_outcome

    event = dict(name='web_search', id='1', status='completed', sources=[{'url': 'https://example.com'}])
    row, links = builtin_outcome(event, sampled_attempt([]), ())
    assert row['business_status'] == 'unknown' and not links
    for status in ('failed', 'searching', 'cancelled'):
        row, links = builtin_outcome(dict(event, status=status), sampled_attempt([]), ['web_search'])
        assert row['status'] == status and row['business_status'] != 'success' and not links

    loop = _make_executor()

    async def stream(**kwargs):
        attempt = sampled_attempt([])
        attempt.tool_offer = _snapshot({'tools': [{'type': 'web_search'}]}, 'fixture', 'sdk_response', (0,))
        yield StreamChunk(content='done', attempt_context=attempt)

    loop.adapter.stream_chat = stream
    await loop._stream_one_turn([], [])
    assert not loop._builtin_events and not loop._builtin_executed


@pytest.mark.asyncio
async def test_actual_web_handler_empty_is_structured(monkeypatch):
    from services.agent.web_search.contracts import SearchResponse
    from tests.tool_runtime_support import MockHandlerExecutor

    search = AsyncMock(return_value=SearchResponse(answer='same', status='empty'))
    monkeypatch.setattr('services.agent.web_search.service.search_web', search)
    result = await MockHandlerExecutor(agent_domain='general')._web_search({'query': '日报'})
    assert isinstance(result, AgentResult) and result.business_facts()['business_status'] == 'empty'
    search.assert_awaited_once()


@pytest.mark.asyncio
async def test_same_name_and_id_separate_on_new_attempt(monkeypatch):
    import json
    from services.agent.tool_loop_executor import _model_messages
    from tests.test_tool_loop_parallel import PARALLEL_TOOLS

    loop, ctx = _make_executor(), _make_hook_ctx()
    monkeypatch.setattr(loop, '_pre_turn_checks', AsyncMock(return_value=True))
    loop.executor.handler.side_effect = [
        AgentResult(summary='same', status='empty'), AgentResult(summary='same', status='success')]
    monkeypatch.setattr('services.agent.stop_policy.synthesize_wrap_up', AsyncMock(return_value=None))
    turns = iter(['a', 'b', 'final'])

    async def sample(*args):
        attempt = next(turns)
        loop.consumed_attempt = sampled_attempt(PARALLEL_TOOLS)
        loop.consumed_attempt.attempt_id = attempt
        calls = {0: _tc('same', 'local_shop_list', json.dumps({'page': attempt}))}
        if attempt == 'final':
            return {}, 'done', 0, 0, 0
        return calls, '', 0, 0, 0

    monkeypatch.setattr(loop, '_stream_one_turn', sample)
    result = await loop.run([], [], [], ctx)
    assert [(r['attempt_id'], r['business_status']) for r in result.tool_outcomes] == [
        ('a', 'empty'), ('b', 'not_started')]
    loop.executor.handler.assert_awaited_once()
    messages = [m for m in _model_messages(ctx.messages) if m['role'] == 'tool']
    assert all('_business_facts' not in m for m in messages)
    states = [json.loads(m['content'].splitlines()[-1])['platform_metadata']['state'] for m in messages]
    assert [row['business_status'] for row in states] == ['empty', 'not_started']
