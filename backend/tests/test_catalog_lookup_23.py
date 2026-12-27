"""Check the adapter contract, native receipt and checkpoint together."""
from copy import deepcopy
import json
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat import content_tools
from tests.test_consumed_dispatch import (
    DISCOVER, SCHEMAS, CollectingExecutionSink, _execute_tools, attempt, call, consumed_functions, mixed,
)
from tests.test_discovery_items_22 import catalogue, context


async def lookup(monkeypatch, args, state=None):
    runtime, prepared, handler, request = mixed(monkeypatch)
    registry = catalogue('file_search', 'web_search', 'code_execute')
    monkeypatch.setattr('services.tools.build_legacy_catalog', lambda: registry)
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context', AsyncMock(return_value=context()))
    if state is not None:
        runtime.checkpoint_base[content_tools.STATE] = dict(state, task_id=str(runtime.task_id))
    before = deepcopy(runtime.checkpoint_base.get(content_tools.STATE))
    prepared.consumed_attempt, _ = await attempt([SCHEMAS[0], registry.require('file_search').to_schema()])
    await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request, blocks=[],
                         turn=0, turn_text='', model_offer=consumed_functions(prepared.consumed_attempt),
                         next_model_round=1, previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
                         sink=CollectingExecutionSink(), calls=[call(DISCOVER, args, 'browse')])
    handler._execute_tool_calls.assert_not_awaited()
    assert runtime.checkpoint_base.get(content_tools.STATE) == before
    return json.loads(prepared.messages[-1]['content'])


@pytest.mark.parametrize('state', [None, {'names': ['web_search'], 'observed_history': {'old': {}}}])
async def test_browse_preserves_state(monkeypatch, state):
    page = await lookup(monkeypatch, {'mode': 'browse'}, state)
    assert page['ok'] and page['categories']
    spec = catalogue('file_search').require('file_search')
    category = next(iter(spec.catalog_groups), spec.domain)
    page = await lookup(monkeypatch, {'mode': 'browse', 'category': category}, state)
    assert any(item['name'] == 'file_search' and item['status'] == 'ready' for item in page['tools'])


@pytest.mark.parametrize('extra,field', [
    ({'query': 'web_search'}, 'query'), ({'cursor': 'foreign'}, 'cursor'), ({'category': []}, 'category'),
    ({'unexpected': 'file_search'}, 'unexpected'), ({'mode': 'unknown'}, 'mode'),
])
async def test_browse_invalid_arguments_never_load(monkeypatch, extra, field):
    receipt = await lookup(monkeypatch, {'mode': 'browse', **extra})
    assert receipt.get('ok') is False or receipt.get('submission_state') == 'not_dispatched'
    assert receipt.get('field') == field or any(
        error['path'] == '$.' + field for error in receipt.get('issues', []))


@pytest.mark.parametrize('mode', ['usage', 'error_help'])
async def test_future_reader_contract_isolated_from_search(monkeypatch, mode):
    # Only the isolated offer provides these readers. No production help or business side effects.
    mode_spec = SCHEMAS[0]['function']['parameters']['properties']['mode']
    assert mode not in mode_spec['enum']
    denied = await lookup(monkeypatch, {'mode': mode})
    assert denied['submission_state'] == 'not_dispatched'
    monkeypatch.setitem(mode_spec, 'enum', [*mode_spec['enum'], mode])
    monkeypatch.setitem(content_tools.CATALOG_READERS, mode,
                        lambda ctx, args, **kwargs: {'ok': True, 'fixture': args['mode']})
    assert await lookup(monkeypatch, {'mode': mode}) == {'ok': True, 'fixture': mode}
