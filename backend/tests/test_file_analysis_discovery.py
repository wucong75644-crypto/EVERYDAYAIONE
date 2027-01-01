"""File analysis discovery must not imply complete coverage or broader permissions."""
from dataclasses import replace

import pytest

from services.handlers.chat.content_tools import discover
from services.tools import ToolContext, ToolPolicy, ToolRegistry
from services.tools.catalog import build_tool_catalog


@pytest.fixture
def file_offer():
    catalog = build_tool_catalog()
    registry = ToolRegistry([catalog.require(name) for name in ("file_search", "file_delete")])
    context = ToolContext(
        actor_user_id="actor", workspace_owner_id="actor", org_id="org",
        context_scope="user", personal_context_allowed=True, agent_domain="general",
        permission_mode="ask", execution_mode="interactive", confirmation_available=True,
        feature_flags={"file_workspace_enabled": True},
    )
    return registry, context


@pytest.mark.parametrize("query", ["完整结构", "文件读取", "文件分析", "file_analyze", "file_analysis"])
def test_retired_tool_not_discoverable(file_offer, query):
    registry, context = file_offer
    assert "file_analyze" not in {hit["name"] for hit in discover(context, query)}
    for limit in ("partial_read", "read"):
        restricted = replace(context, action_limit=limit)
        assert not discover(restricted, query, registry=registry)
        decision = ToolPolicy(registry).decide("file_analyze", restricted, {"path": "report.csv"})
        assert decision.outcome == "deny"
