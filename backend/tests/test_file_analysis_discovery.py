"""File analysis discovery must not imply complete coverage or broader permissions."""
from dataclasses import replace

import pytest

from services.handlers.chat.content_tools import discover
from services.tools import ToolContext, ToolPolicy, ToolRegistry
from services.tools.catalog import build_tool_catalog


@pytest.fixture
def file_offer():
    catalog = build_tool_catalog()
    registry = ToolRegistry([catalog.require(name) for name in ("file_search", "file_analyze", "file_delete")])
    context = ToolContext(
        actor_user_id="actor", workspace_owner_id="actor", org_id="org",
        context_scope="user", personal_context_allowed=True, agent_domain="general",
        permission_mode="ask", execution_mode="interactive", confirmation_available=True,
        feature_flags={"file_workspace_enabled": True},
    )
    return registry, context


def test_analysis_discovery_keeps_coverage_limits(file_offer):
    registry, context = file_offer
    for query in ("完整结构", "文件读取", "文件分析"):
        hit, = discover(context, query, registry=registry)
        assert hit["name"] == "file_analyze"
        assert "分析可能仅覆盖部分数据" in hit["description"]
        assert "完整结构" not in hit["description"]
    for query in ("完整结构图", "内容", "另读内容", "计算", "数量", "位置"):
        assert not discover(context, query, registry=registry), query


def test_analysis_alias_respects_current_permissions(file_offer):
    registry, context = file_offer
    disabled = replace(context, feature_flags={"file_workspace_enabled": False})
    assert not discover(disabled, "完整结构", registry=registry)
    assert not discover(context, "完整结构", blocked={"file_analyze"}, registry=registry)
    for limit in ("partial_read", "read"):
        restricted = replace(context, action_limit=limit)
        assert not discover(restricted, "完整结构", registry=registry)
        decision = ToolPolicy(registry).decide("file_analyze", restricted, {"path": "report.csv"})
        assert decision.outcome == "deny"


def test_shorter_description_matches_do_not_gain_alias_priority(file_offer):
    registry, context = file_offer
    analysis = registry.require("file_analyze")
    original = replace(analysis, discovery=tuple(
        replace(entry, aliases=tuple(word for word in entry.aliases if word != "完整结构"))
        for entry in analysis.discovery
    ))
    baseline = ToolRegistry([registry.require("file_search"), original, registry.require("file_delete")])
    for query in ("完整", "结构"):
        assert discover(context, query, registry=registry) == discover(context, query, registry=baseline)
