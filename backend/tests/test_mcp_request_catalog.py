"""MCP13–15. Only the trusted grant reader is replaced for catalog tests."""
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import get_settings
from services.agent.tool_executor import ToolExecutor
from services.tools import LegacyAdvertisement, ToolPolicy
from services.tools.catalog import build_capability_catalog, build_tool_catalog, request_catalog
from services.tools.mcp_grants import ManagedRead
from services.tools.mcp_profiles import ManagedProfile
from services.tools.mcp_review import review_tools
from tests.test_tool_execution import context


def entry(instance, version=1):
    profile = ManagedProfile("demo", "Demo", "https://demo.example.invalid/mcp", "v1")
    tool, = review_tools([{
        "name": "lookup", "description": "Public lookup",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    }], profile=profile, org_id="org", user_id="actor", instance_id=instance, credential_version=version)["tools"]
    return ManagedRead("org", "actor", instance, profile.profile_id, profile.profile_version,
                       version, tool["digest"], tool["name"], tool["remote_name"]), tool


@pytest.fixture
def scope(monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_connectors_enabled", True)
    return context(feature_flags={"mcp_connectors_enabled": True})


@pytest.mark.asyncio
async def test_request_sample_only_shrinks_and_does_not_pollute_static_catalog(monkeypatch, scope):
    a, b, c = entry("a"), entry("b"), entry("c")
    reader = Mock(return_value=(a, b))
    monkeypatch.setattr("services.tools.mcp_grants.managed_tools", reader)
    db = object()
    first = await request_catalog(db, scope)
    reader.assert_called_once_with(db, org_id="org", user_id="actor")
    name = a[0].name
    assert name != b[0].name
    capability = "mcp.read.d" + a[0].digest
    assert build_capability_catalog(registry=first).capability_tools([capability]) == {name}
    assert build_tool_catalog().get(name) is build_capability_catalog().get(name) is None
    policy = ToolPolicy(first)
    advertised = first.resolve(scope, policy=policy, advertisement=LegacyAdvertisement([], registry=first))
    assert set(advertised.advertised) == {name, b[0].name}
    other = replace(scope, actor_user_id="another", workspace_owner_id="another")
    for narrowed in (replace(scope, org_id="elsewhere"), other,
                     replace(scope, authorized_tool_names=frozenset()), replace(scope, feature_flags={})):
        assert policy.decide(name, narrowed, {}).outcome == "deny"
    reader.return_value = (entry("a", 2), b, c)
    second = await request_catalog(db, scope, frozen=first)
    assert second.get(name) is second.get(c[0].name) is None
    assert second.require(b[0].name).managed_read == b[0]
    assert first.require(name).managed_read == a[0]
    assert (await request_catalog(db, scope)).require(name).managed_read.credential_version == 2
    assert (await request_catalog(db, other)).get(name) is None
    reader.side_effect = PermissionError()
    failed = await request_catalog(db, scope)
    assert failed.get(name) is None and failed.get("file_search") is not None


@pytest.mark.asyncio
async def test_bind_keeps_consumed_calls_and_revocation_precedes_lookup(monkeypatch, scope):
    item = entry("a")
    monkeypatch.setattr("services.tools.mcp_grants.managed_tools", Mock(return_value=(item,)))
    check = Mock(side_effect=PermissionError())
    monkeypatch.setattr("services.tools.mcp_grants.read_access", check)
    db = object()
    runtime = ToolExecutor(db, "actor", "conversation", "org", permission_mode="ask", tool_entrypoint="model").tool_runtime
    monkeypatch.setattr(runtime, "context", lambda *args: scope)
    monkeypatch.setattr("services.tools.runtime.refresh_context", AsyncMock(return_value=scope))
    service = runtime.service
    registry = await request_catalog(db, scope)
    runtime.bind_catalog(registry)
    assert runtime.service is service and runtime.policy.registry is service.registry is registry
    lifecycle = Mock()
    result = await runtime.execute(item[0].name, {}, call_id="call", lifecycle=lifecycle)
    assert result.status == "denied"
    lifecycle.lookup.assert_not_called()
    check.assert_called_once_with(db, item[0])

    check.side_effect = None
    dispatch = AsyncMock()
    monkeypatch.setattr(service, "execute", dispatch)
    result = await runtime.execute(item[0].name, {"unexpected": 1}, call_id="incorrect")
    assert result.error.kind == "MODEL_TOOL_ARGUMENTS_INVALID"
    dispatch.assert_not_called()


@pytest.mark.parametrize("channel", [True, False])
async def test_private_catalog_stops_before_capability_or_credential_query(monkeypatch, scope, channel):
    from services.tools.mcp_executor import MCPExecutor
    from services.tools.mcp_boundary import MCPError
    from services.tools.mcp_spec import managed_spec
    from services.tools.registry import ToolRegistry
    from services.skills.runtime_source import ActorSkillSource
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    if channel:
        scope = replace(scope, context_scope="channel", workspace_owner_id="shared", personal_context_allowed=False)
    else:
        scope = replace(scope, personal_context_allowed=False)
    item = entry("a")
    spec = managed_spec(*item)
    reader, credential = Mock(return_value=(item,)), Mock()
    monkeypatch.setattr("services.tools.mcp_grants.managed_tools", reader)
    monkeypatch.setattr("services.tools.mcp_grants.read_access", credential)
    registry = ToolRegistry([spec])
    assert (await request_catalog(object(), scope)).get(spec.name) is None
    assert ToolPolicy(registry).decide(spec.name, scope, {}).outcome == "deny"
    with pytest.raises(MCPError, match="MCP_AUTH_FAILED"):
        await MCPExecutor(lambda _: scope, object).execute(spec, {}, scope.call_id)
    monkeypatch.setattr("services.skills.runtime_source._check_identity", Mock(return_value=(True, True)))
    monkeypatch.setattr("services.tools.mcp_org.connector_is_enabled", Mock(return_value=True))
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = (
        SimpleNamespace(data={"status": "active"}))
    from tests.test_skill_runtime_source import source_context
    personal = source_context()
    source = ActorSkillSource(SimpleNamespace(db=db), replace(scope, org_id=personal.org_id,
        actor_user_id=personal.actor_user_id, workspace_owner_id="shared" if channel else personal.actor_user_id),
        get_settings())
    assert spec.capability not in (await source._resolution_context([])).available_capabilities
    reader.assert_not_called()
    credential.assert_not_called()
    source.context = personal
    assert spec.capability not in (await source._resolution_context([])).available_capabilities
    reader.reset_mock()
    reader.return_value = ((replace(item[0], org_id=personal.org_id, user_id=personal.actor_user_id), item[1]),)
    assert spec.capability in (await source._resolution_context([])).available_capabilities
    reader.assert_called_once()


@pytest.mark.parametrize("key", ["enum", "const"])
def test_json_schema_distinguishes_boolean_from_numeric_inside_compound_values(key):
    from services.tools.argument_validation import _issues
    from services.tools.spec import freeze

    value = {"nested": [{"flag": True, "number": 1}, False]}
    schema = freeze({key: [value] if key == "enum" else value})
    assert not _issues({"nested": [{"flag": True, "number": 1.0}, False]}, schema)
    assert _issues({"nested": [{"flag": 1, "number": 1.0}, False]}, schema)
    assert _issues({"nested": [{"flag": True, "number": True}, False]}, schema)
    assert _issues({"nested": [{"flag": True, "number": 1}, 0]}, schema)


async def test_nested_enum_rejected_before_first_credential_read_and_on_output(monkeypatch, scope):
    from services.tools.mcp_executor import MCPExecutor
    from services.tools.mcp_boundary import MCPError
    from services.tools.mcp_spec import managed_spec
    from services.tools.mcp_read_result import normalize_read_result

    binding, tool = entry("a")
    tool["output_schema"] = tool["input_schema"] = {"type": "object", "enum": [{"flag": True}]}
    spec = managed_spec(binding, tool)
    credential = Mock()
    monkeypatch.setattr("services.tools.mcp_grants.read_access", credential)
    with pytest.raises(MCPError, match="MCP_ARGUMENTS_INVALID"):
        await MCPExecutor(lambda _: scope, object).execute(spec, {"flag": 1}, scope.call_id)
    credential.assert_not_called()
    with pytest.raises(MCPError, match="MCP_RESULT_INVALID"):
        normalize_read_result({"structuredContent": {"flag": 1}}, spec=spec, context=scope,
                              arguments={"flag": True}, redact_values=())
