"""The host remembers discovery, not grants or decisions to execute."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.handlers.chat import content_tools, tool_progress
from services.tools import catalog
from services.tools.result import ToolResult
from tests.test_discovery_reads import mixed
from tests.test_model_directed_loop import call, execute


async def test_ready_by_purpose_has_no_loading_side_effect(monkeypatch):
    r, p, h, q = mixed(monkeypatch)
    await execute(r, p, h, q, [call(content_tools.DISCOVER, {'query':'搜索网页'}, 'd')])
    row, = json.loads(p.messages[-1]['content'])['tools']
    assert row['name'] == 'web_search' and row['status'] == 'ready'
    assert not content_tools.checkpoint_state(r)['names']
    h._execute_tool_calls.assert_not_awaited()


async def test_repeated_lookup_survives_replay_but_not_replacement(monkeypatch):
    from services.handlers.chat import discovery
    from services.tools.registry import ToolRegistry
    r, p, h, q = mixed(monkeypatch)
    p.model_visible_tools.pop('web_search')
    p.content_visible_tools = {}
    await execute(r, p, h, q, [call(content_tools.DISCOVER, {'query':term}, str(i))
                               for i, term in enumerate(('搜索网页', 'web_search'))])
    state = json.loads(json.dumps(content_tools.checkpoint_state(r)))
    assert state['names'] == ['web_search']
    registry = catalog.build_tool_catalog()
    assert discovery.restore_names(state, registry) == {'web_search'}
    spec = registry.require('web_search')
    schema = spec.to_schema()
    schema['function']['description'] += ' v2'
    for replaced in (replace(spec, schema=schema), replace(spec, source='new.source')):
        assert not discovery.restore_names(state, ToolRegistry([replaced]))
    assert not discovery.restore_names(state, ToolRegistry())
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('revision,mixed_write,expected', [(None,False,1),('v2',False,1),(None,True,1)])
def test_each_result_batch_owns_one_lazy_catalog(monkeypatch, revision, mixed_write, expected):
    build = Mock(wraps=catalog.build_capability_catalog)
    monkeypatch.setattr(catalog, 'build_capability_catalog', build)
    result = Mock(spec=ToolResult, status='success', resource_revision=revision,
                  execution=SimpleNamespace(status='succeeded', cancelled=False),
                  artifacts=SimpleNamespace(emit_payloads=[], form=None, file_ref=None, image_url=None))
    batch = [(call('file_search', {}, 'r'), result, False, '')]
    if mixed_write:
        batch.append((call('file_delete', {}, 'w'), result, False, ''))
    for i in range(2):
        observed, reads = tool_progress.result_facts(batch)
        assert bool(observed) == reads == (not mixed_write)
        assert build.call_count == expected * (i+1)
    assert tool_progress.result_facts([]) == (None, False)
    assert build.call_count == 2*expected


@pytest.mark.parametrize('query', ['generate_image', '生成图片'])
async def test_pending_revision_does_not_disclose_revoked_tool(monkeypatch, query):
    from unittest.mock import AsyncMock
    from tests.test_saved_revision_workflow import customer_case, tools_for
    r, p, h, q, _ = await customer_case(size={'resolution': '2K'})
    p.content_visible_tools = tools_for(r, q)
    ctx = replace(p.execution_context, authorized_tool_names=frozenset())
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context', AsyncMock(return_value=ctx))
    await execute(r, p, h, q, [call(content_tools.DISCOVER, {'query': query}, 'd')])
    assert json.loads(p.messages[-1]['content']) == {'ok': True, 'tools': [], 'status': 'no_match'}
    h._execute_tool_calls.assert_not_awaited()
