"""Discovery in authenticated ordinary chat and in a legacy scoped request."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat.content_tools import DISCOVER
from services.handlers.chat.execution_engine import _run_loop
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution.request_window import chat_input
from tests.test_chat_request_updates import setup
from tests.test_consumed_dispatch import sampling_session, paired
from tests.test_request_action_limit import route
from tests.tool_runtime_support import IdentityDB

TASK = 'manage_scheduled_task'


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('window,extra', [(False, None), (True, None), (True, 'edit'), (True, 'invalid')])
async def test_lookup_and_scheduled_list_preserve_read_boundary(monkeypatch, reverse, window, extra):
    text = '只读查询定时任务列表'
    if window:
        r, p, h, q = setup(text)
    else:
        r, p, h, q, _ = await route(monkeypatch, text, 'read', chat=True)
    r.wait_for_command = asyncio.Event().wait
    h.org_id = 'org'
    h.db = IdentityDB(q.user_id, h.org_id)
    p.execution_context = replace(p.execution_context, org_id=h.org_id, action_limit='read')
    if window:
        r.chat_input_facts = chat_input(r, q, p.execution_context)
    p.core_tools = [TASK]
    wire = []
    calls = [('lookup', DISCOVER, {'query': TASK}), ('read', TASK, {'action': 'list'})]
    if extra:
        action = {'action': 'update', 'task_id': 'task', 'definition': {'time_str': '09:05'}} if extra == 'edit' else {}
        calls.append((extra, TASK, action))
    if reverse:
        calls.reverse()
    p.model_gateway, p.stream_kwargs = sampling_session(calls, wire, 'ordinary'), {}

    async def dispatch(batch, *_args, **kwargs):
        assert kwargs['action_limit'] == 'read'
        return [(entry, '09:00', False, '09:00') for entry in batch]

    h._execute_tool_calls = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    try:
        await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[], runtime=r)
    finally:
        await p.model_gateway.close()
    offered, = [t['function'] for t in wire[0]['tools'] if t['function']['name'] == TASK]
    assert offered['parameters']['properties']['action']['enum'] == ['list']
    paired_by_id = paired(p.messages)
    sample, = [m['tool_calls'] for m in p.messages if m.get('tool_calls')]
    ordered = [m['tool_call_id'] for m in p.messages if m['role'] == 'tool']
    assert ordered == [c['id'] for c in sample]
    receipts = {label: paired_by_id[c['id']] for (label, _, _), c in zip(calls, sample)}
    if extra:
        assert '09:00' not in str(receipts[extra])
        if extra == 'edit':
            assert 'REQUEST_ACTION_RESTRICTED' in receipts[extra]
    assert json.loads(receipts['lookup'])['tools'] == [offered]
    if not window:
        assert 'CHAT_CONTENT_CONTROL_BARRIER' in receipts['read']
        h._execute_tool_calls.assert_not_awaited()
        return
    h._execute_tool_calls.assert_awaited_once()
    read, = h._execute_tool_calls.await_args.args[0]
    assert json.loads(read['arguments']) == {'action': 'list'}
    assert '09:00' in str(receipts['read'])


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('restored', [False, True])
async def test_undelivered_same_batch_never_executes_even_with_old_names(monkeypatch, reverse, restored):
    from services.handlers.chat import content_tools
    from services.handlers.chat.execution_engine import _execute_tools
    from services.model_tool_offer import consumed_functions
    from tests.test_consumed_dispatch import attempt
    from tests.test_discovery_reads import mixed
    from tests.test_model_directed_loop import call

    r, p, h, q = mixed(monkeypatch)
    if restored:
        r.checkpoint_base[content_tools.STATE] = {
            'task_id': str(r.task_id), 'names': ['web_search'], 'observed_history': {},
        }
    p.consumed_attempt, _ = await attempt([content_tools.SCHEMAS[0]])
    offer = consumed_functions(p.consumed_attempt)
    assert 'web_search' not in offer.functions
    calls = [call(DISCOVER, {'query': '搜索网页'}, 'lookup'), call('web_search', {'query': '天气'}, 'search')]
    if reverse:
        calls.reverse()
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, blocks=[], turn=0, turn_text='',
                         model_offer=offer, next_model_round=1, previewed_call_ids=set(),
                         cancellation_event=r.cancellation_event, sink=CollectingExecutionSink(), calls=calls)
    receipts = paired(p.messages)
    assert json.loads(receipts['lookup'])['status'] == 'check_next_turn'
    assert json.loads(receipts['search'])['submission_state'] == 'not_dispatched'
    assert content_tools.checkpoint_state(r)['names'] == ['web_search']
    h._execute_tool_calls.assert_not_awaited()
