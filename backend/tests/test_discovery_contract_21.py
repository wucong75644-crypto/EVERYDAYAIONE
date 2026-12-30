"""Reviewed discovery data lives on the original catalog, outside model schemas."""
from dataclasses import FrozenInstanceError, replace

import pytest

from services.tools import ToolContext, ToolPolicy, ToolRegistry
from services.tools.definitions import knowledge, task
from services.tools.spec import DiscoveryEntry


def context(**flags):
    return ToolContext(actor_user_id="u", workspace_owner_id="u", org_id="org",
                       context_scope="user", personal_context_allowed=True, agent_domain="general",
                       permission_mode="ask", execution_mode="interactive", **flags)


def test_snapshot_normalizes_terms_once_and_never_exports_them():
    aliases = [" REPORT ", "report", "表格"]
    entries = [DiscoveryEntry(aliases=aliases, exclusions=("private note",))]
    original = knowledge.build_specs()[0]
    registered = replace(original, discovery=entries)
    aliases.clear()
    entries.clear()
    assert registered.discovery[0].aliases == ("report", "表格")
    with pytest.raises(FrozenInstanceError):
        registered.discovery[0].aliases = ()
    assert registered.to_schema() == original.to_schema()
    assert not original.discovery


@pytest.mark.parametrize("fields", [
    {}, {"aliases": "not a list"}, {"purposes": ["  "]}, {"actions": [None]},
    {"objects": {"word"}}, {"exclusions": ("only negative",)},
    {"actions": ("list",), "action": " "},
])
def test_invalid_terms_do_not_register(fields):
    with pytest.raises(ValueError):
        DiscoveryEntry(**fields)


@pytest.mark.parametrize("action", [None, "undeclared"])
def test_mixed_entries_must_bind_to_an_existing_action(action):
    with pytest.raises(ValueError):
        replace(task.build_specs()[0], discovery=(DiscoveryEntry(action=action, actions=("edit",)),))


def test_action_filter_follows_live_policy_without_persisting_permissions():
    view = DiscoveryEntry(action="list", actions=("查看",))
    create = DiscoveryEntry(action="create", actions=("创建",))
    spec = replace(task.build_specs()[0], discovery=(view, create))
    registry = ToolRegistry([spec])
    policy = ToolPolicy(registry)
    for limit, expected in [(None, (view, create)), ("read", (view,)), (None, (view, create))]:
        ctx = context(action_limit=limit)
        assert registry.check_access(spec.name, ctx, policy=policy).allowed
        assert registry.discovery_entries(spec, ctx, actions=policy.offered_actions(spec, ctx)) == expected


def test_optional_effect_is_not_a_read_only_search_term():
    read = DiscoveryEntry(actions=("查看",))
    copy = DiscoveryEntry(action="materialize", actions=("复制",))
    base = next(tool for tool in knowledge.build_specs() if tool.name == "knowledge_read")
    spec = replace(base, discovery=(read, copy))
    registry = ToolRegistry([spec])
    policy = ToolPolicy(registry)
    ctx = context(feature_flags={"knowledge_refs_present": True})
    assert registry.discovery_entries(spec, ctx, actions=policy.offered_actions(spec, ctx)) == (read, copy)
    for narrow in (replace(ctx, action_limit="read"), replace(ctx, execution_mode="preflight")):
        assert registry.discovery_entries(spec, narrow, actions=policy.offered_actions(spec, narrow)) == (read,)


@pytest.mark.parametrize("enum", ["list", ["list", None], []])
def test_invalid_schema_cannot_accept_reviewed_actions(enum):
    mixed = task.build_specs()[0]
    schema = mixed.to_schema()
    schema["function"]["parameters"]["properties"]["action"]["enum"] = enum
    with pytest.raises(ValueError):
        replace(mixed, schema=schema, discovery=(DiscoveryEntry(action="list", actions=("查阅",)),))


def test_binding_to_nonexistent_effect_cannot_register():
    base = next(tool for tool in knowledge.build_specs() if tool.name == "knowledge_read")
    with pytest.raises(ValueError):
        replace(base, discovery=(DiscoveryEntry(action="export", actions=("输出",)),))
