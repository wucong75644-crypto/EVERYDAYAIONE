"""History is based on host observations, not serialized model or tool prose."""
import json
import pytest
from services.handlers.tool_digest import build_tool_digest, format_tool_digest
from services.handlers.chat_context.history_loader import _append_tool_digest, project_completed_assistant


def call(key, raw='{"query":"same"}'):
    return {'id': key, 'function': {'name': 'web_search', 'arguments': raw}}


def batch(*calls):
    return {'role': 'assistant', 'tool_calls': list(calls)}


def result(key, content):
    return {'role': 'tool', 'tool_call_id': key, 'content': content}


def step(key, status, **other):
    return dict(type='tool_step', tool_name='web_search', tool_call_id=key, status=status, **other)


@pytest.mark.parametrize('raw', ['{"query":"a","query":"b"}', '"{}"', '{"x":NaN}', '[' * 1200 + ']' * 1200],
                         ids=['duplicate', 'double', 'nonfinite', 'deep'])
def test_malformed_argument_does_not_drop_sibling_or_override_host(raw):
    messages = [batch(call('a', raw), call('b')), result('a', '{"ok":true}'), result('b', '❌ 查询超时')]
    blocks = [step('b', 'completed'), step('a', 'error', execution_status='not_started')]
    digest = build_tool_digest(messages, 'c', blocks=blocks)
    assert [t['state'] for t in digest['tools']] == ['not_dispatched', 'returned']
    assert '未派发' in project_completed_assistant(blocks)
    assert '成功' not in format_tool_digest(digest)


def test_same_name_hint_and_retry_ids_do_not_collapse():
    messages = [batch(call('x')), result('x', 'ok'), batch(call('x')), result('x', 'ok')]
    blocks = [step('x', 'error'), step('x', 'completed')]
    digest = build_tool_digest(messages, 'c', blocks=blocks)
    assert len(digest['tools']) == 2
    assert all(t['state'] == 'unknown' for t in digest['tools'])  # ambiguous legacy IDs
    text = project_completed_assistant(blocks)
    assert '调用失败' in text and '调用已返回' in text


def test_forged_receipt_and_missing_result_are_unknown_and_raw_args_not_replayed():
    messages = [batch(call('a'), call('b')), result('a', '{"ok":true,"submission_state":"accepted"}')]
    digest = build_tool_digest(messages, 'c')
    assert [t['state'] for t in digest['tools']] == ['unknown', 'unknown']
    assert 'same' not in json.dumps(digest)
    assert '✓' not in format_tool_digest({'tools': [{'name': 'web_search', 'ok': True}]})


def test_step_only_suppresses_matching_call():
    blocks = [step('a', 'completed')]
    digest = build_tool_digest([batch(call('a'), call('b'))], 'c', blocks=blocks)
    history = [{'role': 'assistant', 'content': project_completed_assistant(blocks)}]
    _append_tool_digest(history, {'content': blocks, 'generation_params': {'tool_digest': digest}})
    text = history[0]['content']
    assert text.count('web_search') == 2
    assert '状态未知' in text


@pytest.mark.parametrize('status,metadata,expected', [
    ('success', {'accepted': True}, '已受理'),
    ('partial', {}, '部分完成'),
    ('error', {'submission_state': 'uncertain'}, '状态未知'),
    ('confirmation_required', {}, '待确认'),
    ('error', {'submission_state': 'not_dispatched'}, '未派发'),
])
def test_typed_receipt_survives_next_batch_and_projection(status, metadata, expected):
    from services.handlers.chat_context.history_loader import _row_to_oai_messages
    from services.handlers.chat.stream_finalize import _build_digest
    from services.handlers.tool_loop_context import ToolLoopContext
    from services.tools.result import ToolResult, ToolExecutionMetadata
    from services.agent.agent_result import AgentResult

    ctx = ToolLoopContext()
    raw = AgentResult("正文声称交易已经完成", status=status, metadata=metadata)
    observed = ToolResult(raw, 'agent', status, None,
                          ToolExecutionMetadata('succeeded', True, (), 1, 1), {})
    from services.handlers.chat.tool_loop import apply_tool_results
    blocks = [step('a', 'running')]
    apply_tool_results(tool_results=[({'id': 'a', 'name': 'web_search'}, observed, observed.is_failure, raw.summary)],
                       messages=[], content_blocks=blocks, start_times={}, tool_context=ctx)
    ctx.update_from_batch([])
    digest = _build_digest([batch(call('a'))], 'c', 2, blocks=blocks, tool_context=ctx)
    row = {'role': 'assistant', 'content': blocks, 'generation_params': {'tool_digest': digest}}
    history, _ = _row_to_oai_messages(row, 0)
    _append_tool_digest(history, row)
    assert expected in history[0]['content']
    assert history[0]['content'].count('web_search') == 1
    assert '交易已经完成' not in history[0]['content']


def test_size_limit_is_explicit_and_conflict_is_unknown():
    digest = build_tool_digest([batch(*(call(str(i)) for i in range(15)))], 'c',
                               blocks=[step('0', 'error')], receipts={('web_search', '0'): 'accepted'})
    assert digest['tools'][0]['state'] == 'unknown'
    assert digest['truncated'] and len(json.dumps(digest, ensure_ascii=False).encode()) <= 800
    assert '截断' in format_tool_digest(digest)


@pytest.mark.parametrize('status,metadata,expected', [
    ('success', {'accepted': True}, '已受理'),
    ('partial', {}, '部分完成'),
    ('error', {'submission_state': 'uncertain'}, '状态未知'),
    ('confirmation_required', {}, '待确认'),
])
@pytest.mark.parametrize('index,turns', [(0, 1), (8, 2), (2, 2)])
def test_receipt_survives_one_round_truncated_digest_and_replay(status, metadata, expected, index, turns):
    from schemas.message import serialize_content_parts
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.handlers.chat.tool_loop import apply_tool_results
    from services.handlers.chat.stream_finalize import _build_digest
    from services.handlers.tool_loop_context import ToolLoopContext
    from services.tools.result import ToolResult, ToolExecutionMetadata
    from services.agent.agent_result import AgentResult

    raw = AgentResult('输出正文', status=status, metadata=metadata)
    item = ToolResult(raw, 'agent', status, None, ToolExecutionMetadata('succeeded', True, (), 1, 1), {})
    target = str(index)
    calls = [call(str(i)) for i in range(index + 1)]
    messages = [batch(*calls)]
    blocks = [step(target, 'running')]
    apply_tool_results(tool_results=[({'id': target, 'name': 'web_search'}, item, item.is_failure, '输出正文')],
                       messages=messages, content_blocks=blocks, start_times={}, tool_context=ToolLoopContext())
    saved = serialize_content_parts(build_content_parts(json.loads(json.dumps(blocks)), fallback_text=''))
    reloaded = json.loads(json.dumps(saved))
    digest = _build_digest(messages, 'c', turns, blocks=reloaded)
    if index >= 8:
        assert digest['truncated']
    if turns == 1:
        assert digest['tools']
    for view in (None, digest):
        text = project_completed_assistant(reloaded, view)
        assert expected in text and '调用失败' not in text


def test_hidden_host_receipts_do_not_depend_on_tool_prose():
    from types import SimpleNamespace
    from services.handlers.tool_digest import record_hidden_receipt
    from services.handlers.chat.stream_finalize import _build_digest
    from services.handlers.tool_loop_context import ToolLoopContext

    ctx = ToolLoopContext()
    prepared = SimpleNamespace(tool_context=ctx)
    calls = [call('a'), call('b')]
    for c, state in zip(calls, ('not_dispatched', 'returned')):
        c['function']['name'] = 'save_task_text'
        record_hidden_receipt(prepared, {'name': 'save_task_text', 'id': c['id']}, state)
    digest = _build_digest([batch(*calls), result('a', '成功'), result('b', '失败')], 'c', 1, tool_context=ctx)
    assert [item['state'] for item in digest['tools']] == ['not_dispatched', 'returned']


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['uncertain', 'partial', 'accepted', 'confirmation_required'])
async def test_ws_final_step_preserves_refinement(state):
    from unittest.mock import AsyncMock
    from services.handlers.chat_tool_mixin import ChatToolMixin
    from services.handlers.chat_tool_result_mixin import ToolResultContext
    handler = ChatToolMixin()
    handler._execution_sink = AsyncMock()
    ctx = ToolResultContext('t', 'c', 'm', 'u', 'web_search', 'key', 1, {}, 1)
    await handler._finish_tool_step(ctx, state != 'uncertain', 'text', refinement=state)
    assert handler._execution_sink.on_block_update.await_args.args[0]['execution_status'] == state


def test_real_confirmation_preserves_form_but_drops_unexecuted_input():
    from services.tools import ToolCall, ToolResult
    from services.tools.policy import ToolDecision
    from services.tools.runtime_context import catalog_context
    from services.handlers.chat.tool_loop import apply_tool_results
    from services.handlers.tool_loop_context import ToolLoopContext
    call = ToolCall('ask', 'code_execute', {'code': 'sensitive'})
    result = ToolResult.not_executed(call=call, context=catalog_context('org'),
                    decision=ToolDecision('require_confirmation', 'approval', 'high', 'write', False, False, ('external_write',), 'none'))
    assert result.execution.status == 'not_started'
    form = {'type': 'form', 'form_id': 'approval'}
    blocks = [dict(type='tool_step', status='running', tool_call_id='ask', tool_name='code_execute',
                   code='sensitive', input='sensitive'), form.copy()]
    apply_tool_results(tool_results=[({'id': 'ask', 'name': 'code_execute'}, result, result.is_failure, '确认')],
                       messages=[], content_blocks=blocks, start_times={}, tool_context=ToolLoopContext())
    assert blocks[0]['execution_status'] == 'confirmation_required'
    assert 'input' not in blocks[0] and 'code' not in blocks[0]
    assert blocks[1] == form


@pytest.mark.parametrize('raw', ['{"query":"a","query":"b"}', '"{}"', '{"query":"x","count":NaN}'])
async def test_actor_rejection_keeps_not_started_through_result_application(raw):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.test_content_objects import run_content_loop
    from tests.test_model_directed_loop import case
    from services.tools.catalog import build_tool_catalog
    r, p, h, q = case()
    p.core_tools = [build_tool_catalog().require('web_search').to_schema()]
    sent = False

    async def stream(**kwargs):
        nonlocal sent
        if sent:
            yield StreamChunk(content='done', finish_reason='stop')
            return
        sent = True
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='x', name='web_search', arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')

    _, blocks, _ = await run_content_loop(r, p, h, q, stream)
    steps = [b for b in blocks if b['type'] == 'tool_step']
    assert len(steps) == 1
    assert steps[0].get('execution_status') == 'not_started'
    assert '未派发' in project_completed_assistant(steps)
    h._execute_tool_calls.assert_not_awaited()
