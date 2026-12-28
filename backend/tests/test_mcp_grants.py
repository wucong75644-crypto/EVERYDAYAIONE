"""Runtime read grants never borrow a manager's scope or return credentials at discovery."""

from dataclasses import FrozenInstanceError, replace
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from services.tools import mcp_grants as grants
from services.tools.mcp_boundary import MCPError
from services.tools.mcp_profiles import ManagedProfile


@pytest.fixture
def access(monkeypatch):
    org, user, installation = [str(uuid4()) for _ in range(3)]
    profile = ManagedProfile("alpha", "Alpha", "https://alpha.invalid/mcp", "v1")
    tool = dict(name="mcp_a", remote_name="lookup", digest="d" * 64,
                annotations={"readOnlyHint": True})
    grant = dict(org_id=org, user_id=user, instance_id=installation, profile_version=profile.profile_version,
                 credential_version=3, digest=tool["digest"])
    row = dict(profile_id="alpha", instance_id=installation, profile_version=profile.profile_version,
               revision=9, approved=[tool["digest"]], credential_version=3, tools=[tool],
               credential_configured=True, credential_mine=True, snapshot_digest="b" * 64,
               health="connected", enabled=True, removed=False)
    settings = SimpleNamespace(mcp_connectors_enabled=True, mcp_management_enabled=True,
                               mcp_read_grants_json=json.dumps([grant]))
    profiles = {"alpha": profile}
    monkeypatch.setattr(grants, "get_settings", lambda: settings)
    monkeypatch.setattr(grants.mcp_profiles, "managed_profiles", lambda: profiles)
    db = object()
    calls = []
    denied = set()

    def rpc(name, params):
        calls.append((name, params))
        if name == "api_mcp_write_check":
            binding = params["p_binding"]
            assert binding["org_id"] == org
            if binding["digest"] in denied:
                raise PermissionError()
            return SimpleNamespace(execute=lambda: SimpleNamespace(data={"credential_version": 3}))
        assert params["p_org_id"] == org
        if name == "api_mcp_installations":
            result = {"instances": [row]}
        else:
            assert name == "api_mcp_read_material"
            if params["p_tool_digest"] in denied:
                raise RuntimeError("confidential diagnostic")
            result = {"credential_version": 3}
            if params["p_include_material"]:
                result["envelope"] = {"payload_ciphertext": "private"}
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=result))

    scope = Mock(return_value=SimpleNamespace(rpc=rpc))
    monkeypatch.setattr(grants, "scoped_mcp_database", scope)
    return SimpleNamespace(db=db, org=org, user=user, settings=settings, tool=tool, row=row,
                           grant=grant, calls=calls, denied=denied, profiles=profiles, scope=scope,
                           listing=lambda: grants.managed_tools(db, org_id=org, user_id=user))


@pytest.mark.parametrize("invalid", ["[]", "{}", "null", "{", "[null]", '{"digest":"any"}'])
def test_unconfigured_or_malformed_never_reads_db(access, invalid):
    access.settings.mcp_read_grants_json = invalid
    assert access.listing() == ()
    access.scope.assert_not_called()


@pytest.mark.parametrize("change", [
    dict(org_id=str(uuid4())), dict(user_id=str(uuid4())), dict(instance_id=str(uuid4())),
    dict(profile_version="a"*64), dict(credential_version=4), dict(credential_version=True),
    dict(credential_version=3.0), dict(digest="0"*64), dict(extra=True), dict(digest="*"),
])
def test_grant_exact_intersection_not_server_hints(access, change):
    access.settings.mcp_read_grants_json = json.dumps([dict(access.grant, **change)])
    assert not access.listing()
    assert not any(k == "api_mcp_read_material" for k, _ in access.calls)


def test_recheck_frozen_binding_uses_current_snapshot_and_no_implicit_material(access):
    (binding, tool), = access.listing()
    access.scope.assert_called_once_with(access.db, org_id=access.org, actor_user_id=access.user)
    assert tool == access.tool and access.calls[-1][1]["p_include_material"] is False
    with pytest.raises(FrozenInstanceError):
        binding.user_id = str(uuid4())
    access.row.update(revision=15, snapshot_digest="c" * 64)
    _, data = grants.read_access(access.db, binding)
    assert data == {"credential_version": 3}
    assert access.calls[-1][1] == dict(
        p_org_id=access.org, p_instance_id=binding.instance_id, p_revision=15,
        p_profile_version=binding.profile_version, p_credential_version=3,
        p_snapshot_digest="c" * 64, p_tool_digest=tool["digest"],
        p_tool_name=tool["name"], p_remote_name="lookup", p_include_material=False,
    )
    _, material = grants.read_access(access.db, binding, include_material=True)
    assert "envelope" in material
    for flag in (None, 1, "true"):
        with pytest.raises(MCPError):
            grants.read_access(access.db, binding, include_material=flag)
    for other in (replace(binding, remote_name="other"), replace(binding, name="other"),
                  replace(binding, user_id=str(uuid4())), replace(binding, digest="a" * 64)):
        with pytest.raises(MCPError):
            grants.read_access(access.db, other, include_material=True)
    assert sum(params.get("p_include_material") is True for _, params in access.calls) == 1


@pytest.mark.parametrize("drift", [
    dict(credential_configured=False), dict(credential_mine=False), dict(removed=True),
    dict(enabled=False), dict(health="checking"), dict(approved=[]), dict(snapshot_digest=None),
    dict(credential_version=4), dict(profile_version="f"*64), dict(tools=[]),
])
def test_revoked_or_changed_cannot_reuse_discovery(access, drift):
    (binding, _), = access.listing()
    access.row.update(drift)
    with pytest.raises(MCPError, match="MCP_AUTH_FAILED"):
        grants.read_access(access.db, binding, include_material=True)
    assert access.listing() == ()
    assert len(access.calls) == 4


@pytest.mark.parametrize("flag", ["mcp_management_enabled", "mcp_connectors_enabled", "mcp_read_grants_json"])
def test_operator_revocation_before_dispatch(access, flag):
    (binding, _), = access.listing()
    setattr(access.settings, flag, "[]" if flag.endswith("_json") else False)
    assert access.listing() == ()
    with pytest.raises(MCPError):
        grants.read_access(access.db, binding)
    assert len(access.calls) == 2


def test_identity_lock_failure_is_local_to_item_and_sanitized(access):
    (binding, _), = access.listing()
    access.denied.add(binding.digest)
    second = dict(access.tool, digest="e" * 64, name="mcp_b", remote_name="second")
    access.row["tools"].append(second)
    access.row["approved"].append(second["digest"])
    access.settings.mcp_read_grants_json = json.dumps([
        access.grant, dict(access.grant, digest=second["digest"]),
    ])
    (allowed, _), = access.listing()
    assert allowed.remote_name == "second"
    with pytest.raises(MCPError) as error:
        grants.read_access(access.db, binding, include_material=True)
    assert str(error.value) == "MCP_AUTH_FAILED"
    assert error.value.__context__ is None


@pytest.fixture
def pair(access):
    access.tool.update(annotations={"readOnlyHint": False, "idempotentHint": True},
                       input_schema={"type": "object", "properties": {}, "additionalProperties": False})
    status = dict(name="mcp_status", remote_name="status", digest="e" * 64,
                  annotations={"readOnlyHint": True},
                  input_schema={"type": "object", "properties": {"operation_id": {"type": "string"}},
                                "required": ["operation_id"], "additionalProperties": False})
    access.row["tools"].append(status)
    access.row["approved"].append(status["digest"])
    access.grant.update(contract="operation-v1", status_digest=status["digest"])
    access.settings.mcp_write_grants_json = json.dumps([access.grant])
    access.writes = lambda: grants.managed_writes(access.db, org_id=access.org, user_id=access.user)
    return access


@pytest.mark.parametrize("defect", ["contract", "idempotency", "approval", "ambiguous", "status_write",
                                    "schema", "credential", "grant", "identity"])
def test_mutation_requires_independent_paired_grant_and_remains_unreadable(pair, defect):
    (binding, _), = pair.writes()
    assert not pair.listing()
    assert grants.write_access(pair.db, binding) == pair.profiles["alpha"]
    with pytest.raises(MCPError):
        grants.read_access(pair.db, binding, include_material=True)
    status = pair.row["tools"][1]
    if defect == "contract":
        pair.settings.mcp_write_grants_json = json.dumps([dict(pair.grant, contract="other")])
    elif defect == "idempotency":
        pair.tool["annotations"].pop("idempotentHint")
    elif defect == "approval":
        pair.row["approved"].remove(status["digest"])
    elif defect == "ambiguous":
        pair.settings.mcp_write_grants_json = json.dumps([pair.grant, dict(pair.grant, status_digest="c"*64)])
    elif defect == "status_write":
        status["annotations"]["readOnlyHint"] = False
    elif defect == "schema":
        status["input_schema"]["additionalProperties"] = True
    elif defect == "credential":
        pair.denied.add(binding.digest)
    elif defect == "grant":
        pair.settings.mcp_write_grants_json = "[]"
    elif defect == "identity":
        status["remote_name"] = binding.remote_name
    assert not pair.writes() and not pair.listing()
    with pytest.raises(MCPError):
        grants.write_access(pair.db, binding, recovery=True)
    assert {name for name, _ in pair.calls} == {"api_mcp_installations", "api_mcp_write_check"}


@pytest.mark.asyncio
async def test_only_recovery_can_follow_revision_and_approval_is_stale(pair):
    from services.tools import ToolPolicy, LegacyAdvertisement
    from services.tools.catalog import request_catalog
    from services.tools.policy import ToolConfirmation
    from tests.test_tool_execution import context

    ctx = context(org_id=pair.org, workspace_owner_id=pair.user, actor_user_id=pair.user,
                  permission_mode="auto", feature_flags={"mcp_connectors_enabled": True})
    catalog = await request_catalog(pair.db, ctx)
    name = pair.tool["name"]
    spec = catalog.require(name)
    binding = spec.managed_write
    assert not hasattr(spec, "managed_read") and not spec.parallelizable and not spec.cacheable
    policy = ToolPolicy(catalog)
    assert name in catalog.resolve(ctx, policy=policy, advertisement=LegacyAdvertisement([], registry=catalog)).advertised
    for mode in (dict(execution_mode="scheduled"), dict(execution_mode="preflight"), dict(permission_mode="plan")):
        restricted = replace(ctx, **mode)
        assert policy.decide(name, restricted, {}).outcome == "deny"
        assert not (await request_catalog(pair.db, restricted)).get(name)
    first = policy.decide(name, ctx, {})
    assert first.outcome == "require_confirmation"
    confirmation = ToolConfirmation(first.confirmation_binding, "approved")
    pair.row["revision"] += 1
    assert not (await request_catalog(pair.db, ctx, frozen=catalog)).get(name)
    refreshed = ToolPolicy(await request_catalog(pair.db, ctx))
    assert refreshed.decide(name, ctx, {}, confirmation=confirmation).reason == "confirmation_binding_mismatch"
    with pytest.raises(MCPError):
        grants.write_access(pair.db, binding)
    assert grants.write_access(pair.db, binding, recovery=True) == pair.profiles["alpha"]
    assert grants.current_write_binding(pair.db, binding) == replace(binding, revision=pair.row["revision"])
    pair.row["snapshot_digest"] = "a"*64
    with pytest.raises(MCPError):
        grants.write_access(pair.db, binding, recovery=True)
