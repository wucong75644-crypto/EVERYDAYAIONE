"""An exact discovery receipt cannot restore revoked actions or widen the sampled offer."""
import json
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat.content_tools import DISCOVER
from services.tools import ToolPolicy, build_legacy_catalog
from services.tools.model_contracts import offered_schema, project_model_tool
from tests.test_discovery_reads import mixed
from tests.test_model_directed_loop import call, execute
from tests.test_tool_policy import context


@pytest.mark.parametrize('name', ['manage_scheduled_task', 'knowledge_read', 'agent_reach'])
@pytest.mark.parametrize('old_limit,new_limit', [(None, 'read'), ('read', None), (None, None)])
async def test_exact_result_intersects_sampled_and_current(monkeypatch, name, old_limit, new_limit):
    r, p, h, q = mixed(monkeypatch)
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    base = context()
    base = replace(base, feature_flags={**base.feature_flags, 'knowledge_refs_present': True, 'agent_reach_enabled': True})

    def visible(limit):
        schema = offered_schema(registry.require(name), replace(base, action_limit=limit), policy)
        return project_model_tool(schema)['function']

    assert visible('read') != visible(None)
    p.model_visible_tools[name] = deepcopy(visible(old_limit))
    live = replace(base, action_limit=new_limit)
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context', AsyncMock(return_value=live))
    await execute(r, p, h, q, [call(DISCOVER, {'query': ' ' + name.upper() + ' '}, 'lookup')])
    receipt = json.loads(p.messages[-1]['content'])
    assert receipt == {'ok': True, 'status': 'ready', 'tools': [visible(old_limit or new_limit)]}
    assert p.model_visible_tools[name] == visible(old_limit)
    h._execute_tool_calls.assert_not_awaited()


async def test_no_common_action_cannot_fall_back_to_new_options(monkeypatch):
    r, p, h, q = mixed(monkeypatch)
    registry = build_legacy_catalog()
    name = 'manage_scheduled_task'
    tool = registry.require(name).to_schema()['function']
    tool['parameters']['properties']['action']['enum'] = ['create']
    p.model_visible_tools[name] = tool
    live = AsyncMock(return_value=context(action_limit='read'))
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context', live)
    await execute(r, p, h, q, [call(DISCOVER, {'query': name}, 'lookup')])
    assert json.loads(p.messages[-1]['content']) == {'ok': True, 'status': 'no_match', 'tools': []}
    h._execute_tool_calls.assert_not_awaited()
