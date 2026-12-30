"""Persistent read evidence, current qualification and non-authoritative Actor markers."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from services.agent.tool_audit import mcp_audit_columns
from services.task_execution.contracts import TaskError
from services.task_execution.controller import ImportNativeResult
from services.task_execution.native_results import import_result, read_result
from services.tool_invocation_store import hash_tool_arguments
from services.tools import ToolCall, ToolPolicy
from services.tools.catalog import build_capability_catalog
from services.tools.mcp_audit import decorate_result
from services.tools.mcp_checkpoint import remember_invocation, restore_invocations
from services.tools.mcp_read_result import normalize_read_result
from services.tools.mcp_spec import managed_spec
from services.tools.result import ToolResult
from services.tools.result_payload import encode_result
from tests.test_mcp_request_catalog import entry
from tests.test_task_execution_native_results import case


@pytest.fixture
def native(monkeypatch):
    state, ctx, *_ = case()
    org = uuid4()
    ctx = replace(ctx, org_id=str(org), call_id="read-1", feature_flags={"mcp_connectors_enabled": True})
    binding, tool = entry(str(uuid4()))
    binding = replace(binding, org_id=ctx.org_id, user_id=ctx.actor_user_id)
    spec = managed_spec(binding, tool)
    registry = build_capability_catalog()
    registry.register(spec)
    state = state.model_copy(update={"org_id": org, "steps": (
        state.steps[0].model_copy(update={"capability": spec.capability}),),
        "requirements": (state.requirements[0].model_copy(update={"artifact_kind": "text"}),)})
    call = ToolCall(ctx.call_id, spec.name, {})
    decision = ToolPolicy(registry).decide(spec.name, ctx, {})
    result = normalize_read_result({"structuredContent": {"rows": [{"value": "isolated-evidence"}]},
                                    "content": [{"type": "resource_link", "uri": "urn:doc:abc"}]},
                                   spec=spec, context=ctx, arguments={}, redact_values=())
    wrapped = decorate_result(ToolResult.wrap(result, call=call, context=ctx, decision=decision), spec)
    record = dict(id=str(uuid4()), task_id=ctx.task_id, tool_call_id=ctx.call_id, tool_name=spec.name,
                  arguments={}, args_hash=hash_tool_arguments({}), status="succeeded", result=encode_result(wrapped))
    current = Mock(return_value=((binding, tool),))
    monkeypatch.setattr("services.tools.mcp_grants.managed_tools", current)
    monkeypatch.setattr("core.database.get_db", lambda: object())
    value = ImportNativeResult(expected_revision=state.revision, step_id="query", tool_call_id=ctx.call_id, kind="text")
    artifact, body = import_result(state, value, record, owner_task_id=ctx.task_id, context=ctx,
                                   registry=build_capability_catalog())
    return state, ctx, wrapped, artifact, body, record, current


def test_original_receipt_reopens_without_duplicate_data(native):
    state, ctx, result, artifact, body, record, current = native
    assert read_result(state, artifact, record, context=ctx)["text"] == body["text"]
    assert current.call_count == 2
    cols = mcp_audit_columns(result.audit_fields())
    assert cols["capability"] == result.raw.metadata["mcp_read"]["digest"]
    assert cols["connector_id"] == result.raw.metadata["mcp_read"]["instance_id"]
    assert cols["remote_tool_name"] == "lookup"
    actor = SimpleNamespace(task_id=ctx.task_id, turn_id="turn", conversation_id=ctx.conversation_id,
                            mcp_invocations={})
    remember_invocation(actor, result)
    replay = {"mcp_invocations": list(actor.mcp_invocations.values())}
    assert "isolated-evidence" not in str(replay)
    assert restore_invocations(replay, actor) == actor.mcp_invocations


@pytest.mark.parametrize("damage", ["other_task", "other_org", "revoked", "expired", "changed_name",
                                    "changed_args", "changed_tool", "changed_origin", "changed_summary",
                                    "changed_version", "model_override"])
def test_managed_reopen_rejects_damage(monkeypatch, native, damage):
    state, ctx, _, artifact, _, record, current = native
    ext = record["result"]["tool_result"]
    if damage == "other_task":
        ctx = replace(ctx, task_id=str(uuid4()))
    elif damage == "other_org":
        ctx = replace(ctx, org_id=str(uuid4()))
    elif damage == "revoked":
        current.return_value = ()
    elif damage == "expired":
        monkeypatch.setattr("services.tools.mcp_read_result.time.time", lambda: 10**12)
    elif damage == "changed_name":
        ext["audit"]["remote_tool_name"] = "other"
    elif damage == "changed_args":
        record["arguments"] = {"other": True}
        record["args_hash"] = ext["audit"]["args_hash"] = hash_tool_arguments(record["arguments"])
    elif damage == "changed_tool":
        ext["audit"]["capability"] = "b" * 64
    elif damage == "changed_origin":
        ext["raw"]["metadata"]["mcp_read"]["user_id"] = "other"
    elif damage == "changed_summary":
        ext["raw"]["summary"] = "other"
    elif damage == "changed_version":
        ext["audit"]["credential_version"] += 1
    else:
        ext["model_overrides"] = {"tool_loop": "other"}
    with pytest.raises(TaskError):
        read_result(state, artifact, record, context=ctx)


def test_reviewed_business_error_has_auditable_source_without_private_diagnostics():
    from tests.test_tool_execution import context

    binding, tool = entry(str(uuid4()))
    tool["input_schema"]["properties"]["query"] = {"type": "string"}
    tool["examples"] = [{"error_code": "STALE", "arguments": {"query": "old"},
                         "correction": {"query": "new"}}]
    spec = managed_spec(binding, tool)
    registry = build_capability_catalog()
    registry.register(spec)
    ctx = context(task_id="task", feature_flags={"mcp_connectors_enabled": True})
    args = {"query": "old"}
    call = ToolCall(ctx.call_id, spec.name, args)
    decision = ToolPolicy(registry).decide(spec.name, ctx, args)
    raw = normalize_read_result(
        {"isError": True, "structuredContent": {"error": {"code": "STALE", "field": "query"}}},
        spec=spec, context=ctx, arguments=args, redact_values=(),
    )
    result = decorate_result(ToolResult.wrap(raw, call=call, context=ctx, decision=decision), spec)
    columns = mcp_audit_columns(result.audit_fields())
    assert columns["error_code"] == "MCP_TOOL_ERROR"
    assert columns["invocation_status"] == "succeeded"
    assert columns["connector_id"] == binding.instance_id
    assert not mcp_audit_columns(dict(result.audit, error_code="private diagnostic"))


def test_frozen_proposal_binds_original_wire_arguments():
    from services.handlers.chat.turn_catalog import _proof

    runtime = SimpleNamespace(task_id="t", turn_id="turn", conversation_id="chat")
    binding, _ = entry("a")
    call = dict(id="c", name=binding.name, arguments="{}")
    assert _proof(runtime, call, binding) != _proof(runtime, dict(call, arguments='{"q":1}'), binding)


@pytest.mark.parametrize("channel", [True, False])
def test_private_reopen_checks_scope_before_reading_catalog(native, channel):
    state, ctx, _, artifact, _, record, current = native
    private_off = replace(ctx, personal_context_allowed=False)
    if channel:
        private_off = replace(private_off, context_scope="channel", workspace_owner_id="shared")
    current.reset_mock()
    with pytest.raises(TaskError):
        read_result(state, artifact, record, context=private_off)
    current.assert_not_called()
