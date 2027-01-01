"""Host-only evidence for public receipts, independent of provider prose."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.agent_result import AgentResult
from services.handlers.chat import content_tools
from services.handlers.chat.execution_engine import _execute_tools
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.outcome_builder import _build_part
from services.public_tool_steps import public_step
from services.tools import ToolCall, ToolPolicy, build_legacy_catalog
from services.tools.result import ToolResult
from tests.test_chat_tool_argument_repairs import setup, WEB
from tests.test_task_execution_model_bridge import call
from tests.test_tool_policy import context


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())


async def run(host, blocks, *calls):
    runtime, prepared, handler, request = host
    sink = CollectingExecutionSink()
    handler._execution_sink = sink
    await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request,
                         calls=list(calls), blocks=blocks, turn=0, turn_text='', next_model_round=1,
                         previewed_call_ids=set(), cancellation_event=runtime.cancellation_event, sink=sink)
    return sink.blocks


@pytest.mark.parametrize('mode', [
    'exact', 'unknown_coverage', 'changed', 'cached', 'replayed', 'wrong_id',
    'wrong_actor', 'partial', 'error', 'ambiguous', 'changed_input', 'restricted',
])
async def test_host_argument_repair_and_execution_are_distinct(mode, monkeypatch):
    from services.handlers.chat_tool_mixin import ChatToolMixin
    from services.handlers.chat_tool_result_mixin import ChatToolResultMixin, ToolResultContext
    monkeypatch.setattr(ChatToolResultMixin, '_audit_tool_result', Mock())
    host = setup()
    runtime, prepared, handler, request = host
    prepared.content_visible_tools = {'web_search': dict(WEB, parameters=dict(WEB['parameters'], additionalProperties=False))}
    blocks = []
    calls = [call('web_search', {'query': 'flower', 'extra': 1}, 'invalid')]
    if mode == 'ambiguous':
        calls.append(call('web_search', {'query': 'flower', 'extra': 2}, 'other'))
    seen = await run(host, blocks, *calls)
    handler._execute_tool_calls.assert_not_awaited()
    assert seen[0]['business_facts']['dispatch'] == 'not_started'
    assert seen[0]['error_category'] == 'arguments'
    assert _build_part(blocks[0]).error_category == 'arguments'
    assert '_argument_repair' not in public_step(blocks[0])
    assert 'error_category' not in public_step(dict(blocks[0], _workspace_sources={}))
    assert 'error_category' not in public_step(dict(blocks[0], error_category='sensitive'))

    if mode == 'changed_input':
        host = (runtime, prepared, handler, replace(request, context_anchor=Mock(input_message_id='new-input')))
    if mode == 'restricted':
        blocks[0]['business_facts']['restricted'] = True

    async def dispatch(calls, *_args, **_kwargs):
        entry, = calls
        name, key = entry['name'], entry['id']
        ctx = context(task_id=runtime.task_id, conversation_id=request.conversation_id, call_id=key,
                      actor_user_id=request.user_id, workspace_owner_id=request.user_id, org_id=None)
        args = json.loads(entry['arguments'])
        decision = ToolPolicy(build_legacy_catalog()).decide(name, ctx, args)
        raw = (AgentResult('secret', status='error', metadata={'public_error_code': 'TOOL_TIMEOUT'})
               if mode == 'error' else AgentResult('ok', metadata={} if mode == 'unknown_coverage'
                   else {'coverage': 'partial' if mode == 'partial' else 'complete'}))
        result = ToolResult.wrap(raw, call=ToolCall(key, name, args), context=ctx, decision=decision)
        if mode in ('cached', 'replayed'):
            result = replace(result, execution=replace(result.execution, **{mode: True}))
        if mode == 'wrong_id':
            result = replace(result, audit=dict(result.audit, tool_call_id='other'))
        if mode == 'wrong_actor':
            result = replace(result, audit=dict(result.audit, actor_user_id='other'))
        delivery = ChatToolMixin()
        delivery._execution_sink = handler._execution_sink
        receipt = ToolResultContext(runtime.task_id, request.conversation_id, request.message_id,
                                    request.user_id, name, key, 0, args, 1, prepared.execution_context)
        return [await delivery._process_tool_result(entry, result, receipt)]

    handler._execute_tool_calls.side_effect = dispatch
    seen = await run(host, blocks, call('web_search', {'query': 'rose' if mode == 'changed' else 'flower'}, 'retry'))
    last = blocks[-1]
    if mode in ('exact', 'unknown_coverage'):
        assert _build_part(last).resolution_kind == seen[-1]['resolution_kind'] == 'arguments'
        if mode == 'unknown_coverage':
            assert seen[-1]['business_facts']['coverage'] == 'unknown'
            assert 'resolves_tool_call_ids' not in public_step(dict(last, resolution_kind=None))
            assert 'resolves_tool_call_ids' not in public_step(dict(last, resolution_kind='other'))
            assert 'resolves_tool_call_ids' not in public_step(dict(last, resolves_tool_call_ids=['a', 'b']))
            for conflict in ({'truncated': True}, {'has_more': True}, {'dispatch': 'replayed'},
                             {'business_status': 'waiting', 'submission_state': 'accepted'}):
                facts = dict(last['business_facts'], **conflict)
                assert 'resolution_kind' not in public_step(dict(last, business_facts=facts))
        assert last.get('resolves_tool_call_ids') == ['invalid'], blocks
        assert _build_part(last).resolves_tool_call_ids == seen[-1]['resolves_tool_call_ids']
    else:
        assert 'resolves_tool_call_ids' not in last
    if mode == 'error':
        assert seen[-1]['error_category'] == 'timeout'
        assert seen[-1]['business_facts']['dispatch'] == 'started'
        assert 'secret' not in str(public_step(seen[-1]))
        assert _build_part(last).error_category == 'timeout'


@pytest.mark.parametrize('page,denied', [(False, False), (True, False), (True, True)])
async def test_history_read_uses_existing_scoped_source(monkeypatch, page, denied):
    host = setup()
    runtime, prepared, handler, request = host
    prepared.content_controls_available = True
    prepared.content_visible_tools = {content_tools.READ: next(
        t['function'] for t in content_tools.model_tools(content_tools.SCHEMAS)
        if t['function']['name'] == content_tools.READ)}
    args = {'list_tool_steps': True}
    if page:
        args.update(message_id=str(uuid4()), step_offset=4)
    source = Mock(return_value={'tool_history': []}, side_effect=PermissionError('CHAT_SOURCE_DENIED') if denied else None)
    monkeypatch.setattr(content_tools, 'source_text', source)
    await run(host, [], call(content_tools.READ, args, 'history'))
    source.assert_called_once()
    db, task, ctx, params = source.call_args.args
    assert db is handler.db and task == runtime.task_id and params == args
    assert str(ctx.actor_user_id) == str(request.user_id)
    receipt = next(m['content'] for m in prepared.messages if m.get('tool_call_id') == 'history')
    assert ('CHAT_SOURCE_DENIED' if denied else 'tool_history') in str(receipt)
    handler._execute_tool_calls.assert_not_awaited()


async def test_host_denial_before_dispatch_closes_preview_and_digest():
    from services.handlers.tool_digest import step_state

    host = setup()
    _, prepared, handler, _ = host
    denied = call('web_search', {'query': 'flower'}, 'declined')
    prepared.image_arguments = Mock(repair=None, stop_message=None, corrections={})
    prepared.image_arguments.filter_calls.return_value = (
        [], [(denied, AgentResult('secret', status='error'), True, 'secret')])
    previous = dict(type='tool_step', tool_name='web_search', tool_call_id='declined', status='completed')
    blocks = [dict(previous)]
    seen = await run(host, blocks, denied)
    handler._execute_tool_calls.assert_not_awaited()
    assert blocks[0] == previous
    assert len(seen) == 1 and seen[0] == public_step(blocks[-1])
    assert step_state(seen[0]) == 'not_dispatched'
    assert 'error_category' not in seen[0] and 'secret' not in str(seen)
    assert _build_part(blocks[-1]).business_facts.dispatch == 'not_started'
    receipts = [m for m in prepared.messages if m.get('tool_call_id') == 'declined']
    assert len(receipts) == 1 and receipts[0]['_business_facts'] == seen[0]['business_facts']
