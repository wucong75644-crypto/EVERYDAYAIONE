"""Real control/offer paths, no provider or external tool requests."""
import json

import pytest

from services.handlers.chat import content_tools
from services.handlers.chat.stream_finalize import _build_digest
from services.handlers.tool_digest import format_tool_digest, record_hidden_receipt
from tests.test_discovery_reads import mixed
from tests.test_model_directed_loop import call, execute
from tests.test_request_denial_projection import batch
from services.handlers.chat.execution_sink import CollectingExecutionSink


def digest(prepared, blocks):
    return _build_digest(prepared.messages, 'test', 1, blocks=blocks, tool_context=prepared.tool_context)


@pytest.mark.parametrize('query,status,expected', [
    ('zzzqqq', 'no_match', 'miss'),
    ('web_search', 'ready', 'returned'),
    ('搜索网页', 'check_next_turn', 'returned'),
])
async def test_one_turn_discovery(monkeypatch, query, status, expected):
    r, p, h, q = mixed(monkeypatch)
    blocks = await execute(r, p, h, q, [call(content_tools.DISCOVER, {'query': query}, 'lookup')])
    message = next(m for m in p.messages if m['role'] == 'tool')
    assert json.loads(message['content'])['status'] == status
    message['content'] = '{"ok":false,"status":"error"}'
    view = digest(p, blocks)
    assert view['tools'] == [dict(name=content_tools.DISCOVER, call_id='lookup', state=expected)]
    assert ('本次查找未匹配' in format_tool_digest(view)) == (expected == 'miss')
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('name', ['file_analyze', 'code_execute'])
async def test_hidden_unoffered(monkeypatch, name):
    r, p, h, q = mixed(monkeypatch)
    blocks = []
    await batch((r, p, h, q), [call(name, {}, 'hidden')], blocks, CollectingExecutionSink())
    assert not blocks
    assert 'TOOL_NOT_OFFERED' in str(p.messages)
    assert digest(p, blocks)['tools'] == [dict(name=name, call_id='hidden', state='not_dispatched')]
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('reverse', [True, False])
async def test_empty_image_page_is_a_return_not_a_search_miss(monkeypatch, reverse):
    r, p, h, q = mixed(monkeypatch)
    p.model_visible_tools[content_tools.LIST_IMAGES] = content_tools.LIST_IMAGES_SCHEMA['function']
    monkeypatch.setattr('services.task_execution.image_history.page', lambda *_: {'ok': True, 'images': []})
    calls = [call(content_tools.LIST_IMAGES, {'limit': 2}, 'images'),
             call(content_tools.DISCOVER, {'query': 'zzzqqq'}, 'lookup')]
    if reverse:
        calls.reverse()
    blocks = await execute(r, p, h, q, calls)
    assert any('"images": []' in str(m.get('content')) for m in p.messages)
    view = digest(p, blocks)
    assert [t['call_id'] for t in view['tools']] == [c['id'] for c in calls]
    assert {t['call_id']: t['state'] for t in view['tools']} == {'images': 'returned', 'lookup': 'miss'}
    record_hidden_receipt(p, calls[0], 'error')
    assert digest(p, blocks)['tools'][0]['state'] == 'unknown'


async def test_empty_hosted_lookup_is_not_a_miss(monkeypatch):
    from services.handlers.chat.execution_engine import _execute_tools
    from services.model_tool_offer import ConsumedTools
    r, p, h, q = mixed(monkeypatch)
    offer = ConsumedTools(functions={content_tools.DISCOVER: content_tools.SCHEMAS[0]['function']}, hosted=frozenset({'hosted_search'}))
    blocks = []
    await _execute_tools(runtime=r, prepared=p, handler=h, request=q, blocks=blocks, model_offer=offer,
                         calls=[call(content_tools.DISCOVER, {'query': 'hosted_search'}, 'lookup')],
                         turn=0, turn_text='', next_model_round=1, previewed_call_ids=set(),
                         cancellation_event=r.cancellation_event, sink=CollectingExecutionSink())
    response = json.loads(next(m['content'] for m in p.messages if m['role'] == 'tool'))
    assert response['tools'] == [] and response['status'] == 'hosted'
    assert digest(p, blocks)['tools'][0]['state'] == 'returned'


def test_long_actor_ids_keep_the_previous_five_calls_and_truncation_marker():
    from services.handlers.tool_digest import build_tool_digest
    observations = [(content_tools.DISCOVER, 'miss'), (content_tools.LIST_IMAGES, 'returned'),
                    (content_tools.DISCOVER, 'miss'), ('file_search', 'returned'),
                    ('code_execute', 'not_dispatched'), ('file_analyze', 'not_dispatched')]
    calls, receipts = [], {}
    for i, (name, state) in enumerate(observations):
        key = str(i).zfill(63 if i == 3 else 88)
        calls.append({'id': key, 'function': {'name': name}})
        receipts[name, key] = state
    view = build_tool_digest([{'role': 'assistant', 'tool_calls': calls}], 'c', receipts=receipts)
    assert [t['call_id'] for t in view['tools']] == [call['id'] for call in calls[:5]]
    assert view['truncated'] and len(json.dumps(view, ensure_ascii=False).encode()) <= 800
