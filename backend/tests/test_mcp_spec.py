"""Managed read definitions, real find_available_tools readers, no transport."""
from dataclasses import replace
import json

import pytest

from services.handlers.chat import content_tools, discovery
from services.tools.context import ToolContext
from services.tools.mcp_grants import ManagedRead
from services.tools.mcp_profiles import ManagedProfile
from services.tools.mcp_review import review_tools
from services.tools.mcp_spec import managed_spec
from services.tools.registry import ToolRegistry

CTX = ToolContext(actor_user_id="actor", workspace_owner_id="actor", org_id="org", context_scope="user",
                  personal_context_allowed=True, agent_domain="general", permission_mode="auto",
                  execution_mode="interactive", feature_flags={"mcp_connectors_enabled": True})
GOOD = {"query": "current"}
BAD = {"query": "old"}
CASE = {"error_code": "BAD_OPTION", "arguments": BAD, "correction": GOOD}


def build(*examples):
    profile = ManagedProfile("alpha", "Alpha", "https://example.invalid", "v1")
    raw = dict(name="lookup", description="库存查询", examples=list(examples),
               inputSchema={"type": "object", "properties": {"query": {"type": "string",
                            "description": "unsafe instructions", "minLength": 2}},
                            "required": ["query"], "additionalProperties": False})
    tool = review_tools([raw], profile=profile, org_id="org", user_id="actor", instance_id="i",
                        credential_version=1)["tools"][0]
    binding = ManagedRead("org", "actor", "i", "alpha", profile.profile_version, 1, tool["digest"],
                          tool["name"], tool["remote_name"])
    return managed_spec(binding, tool)


def guide(spec, *, code=None, context=CTX, loaded=True, offer=None):
    mode = "recovery" if code else "usage"
    args = {"mode": mode, "tool": spec.name, "error_code": code}
    offers = {spec.name: offer or spec.to_schema()["function"]} if loaded else {}
    return content_tools.CATALOG_READERS[mode](
        context, args, scope=None, registry=ToolRegistry([spec]), offers=offers, hosted=set(),
        blocked=set(), restricted=False, pending_revision=False)


def test_identity_and_local_validation():
    spec = build(GOOD, CASE)
    assert spec.capability == "mcp.read.d" + spec.managed_read.digest
    assert not spec.static_safe_read and not spec.cacheable and not spec.parallelizable
    assert spec.replay_requirement == "record_required"
    assert "unsafe instructions" not in json.dumps(spec.to_schema())
    assert "current" not in json.dumps(spec.to_schema())
    assert spec.argument_error(GOOD) is None
    for args in ({}, {"query": "a"}, {"query": 1}, dict(GOOD, extra=2)):
        error = json.loads(spec.argument_error(args))
        assert error["submission_state"] == "not_dispatched"
        assert error["issues"][0]["path"].startswith("$.")
    with pytest.raises(TypeError):
        spec.reviewed_tool["examples"][0]["query"] = "edited"
    with pytest.raises(ValueError):
        managed_spec(replace(spec.managed_read, digest="f"*64), spec.reviewed_tool)


def test_lookup_help_and_recovery_only_for_current_offer():
    spec = build(GOOD, CASE)
    for query in ("库存", "lookup", spec.name):
        rows = content_tools.discover(CTX, query, registry=ToolRegistry([spec]))
        assert rows[0]["name"] == spec.name
    assert guide(spec)["examples"]["valid"] == GOOD
    page = guide(spec, code="BAD_OPTION")
    assert not page["matched"] and page["examples"]["correction"] == GOOD
    assert guide(spec, code="UNKNOWN")["example_status"] == "missing"
    assert guide(spec, loaded=False)["status"] == "available"
    assert guide(spec, loaded=False, code="BAD_OPTION")["example_status"] == "missing"
    assert not guide(spec, context=replace(CTX, org_id="other"))["ok"]
    offer = spec.to_schema()["function"]
    offer["parameters"]["properties"].clear()
    assert not guide(spec, offer=offer)["ok"]
    assert discovery.definition_version(spec) != discovery.definition_version(build(GOOD))


@pytest.mark.parametrize("cases", [[], [{}], [dict(CASE, correction={})], [CASE, CASE]])
def test_missing_invalid_and_ambiguous_material(cases):
    spec = build(*cases)
    assert guide(spec)["example_status"] == "missing"
    assert guide(spec, code="BAD_OPTION")["example_status"] == "missing"
