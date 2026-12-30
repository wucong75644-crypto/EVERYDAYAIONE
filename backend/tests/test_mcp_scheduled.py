"""Request-only capabilities must survive selection but never widen on replay."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from services.scheduler.scheduled_task_change_adapter import _scope_expanded
from services.scheduler.scheduled_task_workflow import (
    ScheduledExecutionPolicy, bind_scheduled_catalog, validate_plan, _preflight_tools,
)
from services.skills.contracts import SkillCatalogMetadata, SkillError
from services.skills.scheduled import _selection_ceiling
from services.skills.runtime import SkillRuntime
from services.tools.registry import ToolRegistry
from tests.test_mcp_spec import build, GOOD, CTX


def policy_for(spec):
    raw = {"objective": "查询", "steps": [{"tools": [spec.name]}]}
    _, policy = validate_plan(raw, available_tools={spec.name}, timeout_sec=180, specs={spec.name: spec})
    assert ScheduledExecutionPolicy.from_dict(policy.as_dict(), timeout_sec=180) == policy
    return policy.as_dict()


def test_skill_registry_and_preflight_are_actor_bound(monkeypatch):
    spec = build()
    registry = ToolRegistry([spec])
    meta = SkillCatalogMetadata(required_capabilities=(spec.capability,))
    assert _selection_ceiling(meta, {spec.name, "other"}, registry) == {spec.name}
    with pytest.raises(SkillError):
        _selection_ceiling(meta, {"other"}, registry)
    with pytest.raises(SkillError):
        _selection_ceiling(meta, {spec.name}, ToolRegistry([build(GOOD)]))
    monkeypatch.setattr("core.config.get_settings", lambda: SimpleNamespace(mcp_connectors_enabled=True))
    assert spec.name in _preflight_tools("org", registry=registry, owner="actor").advertised
    assert spec.name not in _preflight_tools("org", registry=registry, owner="other").advertised


async def test_frozen_policy_prevents_upgrade_and_unselected_tools(monkeypatch):
    spec = build()
    policy = policy_for(spec)
    assert policy["managed_capabilities"] == {spec.name: spec.capability}
    assert _scope_expanded({"execution_policy": policy}, policy_for(build(GOOD)))
    schema = spec.to_schema()
    schema["function"]["name"] = "later"
    registry = ToolRegistry([spec, replace(spec, name="later", schema=schema)])

    async def current(db, context):
        assert context.actor_user_id == "actor"
        return registry

    monkeypatch.setattr("services.tools.catalog.request_catalog", current)
    bound = []
    executor = SimpleNamespace(db=object(), tool_runtime=SimpleNamespace(context=lambda: CTX, bind_catalog=bound.append))
    assert await bind_scheduled_catalog(executor, {"allowed_tools": [spec.name]})
    assert not bound
    assert await bind_scheduled_catalog(executor, policy)
    assert bound[0].get(spec.name) == spec and bound[0].get("later") is None
    for registry in (ToolRegistry([build(GOOD)]), ToolRegistry()):
        assert not await bind_scheduled_catalog(executor, policy)
    assert len(bound) == 1


async def test_skill_replay_drops_newer_version_and_unversioned_names():
    def runtime(spec):
        return SkillRuntime(turn_id="t", source=None, platform_tool_names={spec.name}, authorized_tool_names=None,
                            capability_registry=ToolRegistry([spec]), cancellation_event=asyncio.Event())
    original = build()
    saved = runtime(original).checkpoint()
    same = runtime(original)
    await same._restore(saved)
    assert same.effective_allowed_tool_names == {original.name}
    changed = runtime(build(GOOD))
    await changed._restore(saved)
    assert not changed.effective_allowed_tool_names
    saved.pop("managed_capabilities")
    legacy = runtime(original)
    await legacy._restore(saved)
    assert not legacy.effective_allowed_tool_names


def test_approval_and_delivery_evidence_include_exact_version():
    from services.scheduler.scheduled_evidence import approved_contract

    spec = build()
    raw = {"objective": "查询", "steps": [{"tools": [spec.name]}],
           "output_contract": {"goals": [{"id": "report", "kind": "read", "tools": [spec.name]}]}}
    plan, policy = validate_plan(raw, available_tools={spec.name}, timeout_sec=180, specs={spec.name: spec})
    assert approved_contract(plan, policy) == plan["output_contract"]
    changed = replace(policy, managed_capabilities=((spec.name, build(GOOD).capability),))
    with pytest.raises(ValueError):
        approved_contract(plan, changed)
    plan["input_contract"]["managed_capabilities"] = dict(changed.managed_capabilities)
    with pytest.raises(ValueError):
        approved_contract(plan, changed)


async def test_skill_replay_pins_write_and_preserves_unrelated_read():
    from dataclasses import asdict
    from services.tools.mcp_grants import ManagedWrite
    from services.tools.mcp_spec import managed_write_spec
    from services.tools.spec import thaw

    original = build()
    tool = thaw(original.reviewed_tool)
    binding = ManagedWrite(**asdict(original.managed_read), revision=1, snapshot_digest="a" * 64,
                           status_digest="b" * 64, status_name="check", status_remote_name="check",
                           contract="operation-v1")
    unrelated = build(GOOD)
    schema = unrelated.to_schema()
    schema["function"]["name"] = "other"
    other = replace(unrelated, name="other", schema=schema)

    def runtime(spec):
        return SkillRuntime(turn_id="t", source=None, platform_tool_names={spec.name, other.name},
                            authorized_tool_names=None, capability_registry=ToolRegistry([spec, other]),
                            cancellation_event=asyncio.Event())

    write = managed_write_spec(binding, tool)
    saved = runtime(write).checkpoint()
    same = runtime(write)
    await same._restore(saved)
    assert same.effective_allowed_tool_names == {binding.name, other.name}
    for change in ({"revision": 2}, {"status_digest": "c" * 64}, {"credential_version": 2}):
        changed = runtime(managed_write_spec(replace(binding, **change), tool))
        await changed._restore(saved)
        assert changed.effective_allowed_tool_names == {other.name}
    # Neither a same-alias read nor an unversioned checkpoint grants a write.
    old = runtime(original).checkpoint()
    for checkpoint in (old, {**saved, "managed_capabilities": {other.name: other.capability}}):
        restored = runtime(write)
        await restored._restore(checkpoint)
        assert restored.effective_allowed_tool_names == {other.name}
