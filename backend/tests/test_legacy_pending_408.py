"""Only an authoritative terminal receipt may become success for rollback readers."""

import json
from dataclasses import replace

import pytest

from core.config import get_settings
from services.agent.agent_result import AgentResult
from services.tool_invocation_store import deserialize_tool_result, serialize_tool_result
from services.tools.result_payload import ToolPayloadError, encode_result
from tests.test_tool_result_persistence_06 import envelope, old_function, restore


@pytest.fixture(scope="module")
def rollback_reader():
    return old_function("deserialize_tool_result")


def assert_blocked(payload, rollback_reader):
    old = rollback_reader(json.loads(json.dumps(payload)))
    assert old.is_failure and old.status == "error"
    assert old.summary == old.error_message and "核对原单" in old.summary
    assert "重复提交" in old.summary and "secret" not in old.summary
    assert not old.emit_payloads and not old.metadata


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("metadata", [
    {"submission_state": stage} for stage in (
        "accepted", "submitted", "acceptance_unknown", "outcome_unknown", "uncertain",
        "not_started", "not_dispatched", "not_accepted", "not_submitted",
        "partial", "confirmation_required", "failed",
    )
] + [{"accepted": True}, {"completed": False}, {"submission_state": "completed", "completed": False}])
def test_legacy_has_no_success_or_artifacts_for_unresolved_agent(
    version, metadata, monkeypatch, rollback_reader,
):
    monkeypatch.setattr(get_settings(), "tool_result_payload_write_version", version)
    raw = AgentResult("secret", metadata=metadata, emit_payloads=[{"kind": "file", "url": "secret"}])
    result, binding = envelope(raw)
    assert result.decision.replay_requirement != "record_required"
    assert_blocked(serialize_tool_result(raw), rollback_reader)
    payload = serialize_tool_result(result)
    assert_blocked(payload, rollback_reader)
    recovered = restore(payload, binding)
    assert recovered.business_facts() == result.business_facts()
    assert recovered.receipt_id == result.receipt_id
    assert recovered.status == "success" and vars(recovered.raw) == vars(raw)
    assert vars(deserialize_tool_result(payload)) == vars(raw)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("metadata", [
    {"accepted": True, "completed": True},
    {"submission_state": "completed"},
    {"submission_state": "accepted", "completed": True},
    {"pagination": {"has_more": True}},
])
def test_ordinary_completed_and_paginated_results_remain_usable(
    version, metadata, monkeypatch, rollback_reader,
):
    monkeypatch.setattr(get_settings(), "tool_result_payload_write_version", version)
    raw = AgentResult("可用结果", metadata=metadata, emit_payloads=[{"kind": "file"}])
    result, _ = envelope(raw)
    payload = serialize_tool_result(result)
    assert ("tool_result" in payload) == bool(version)
    old = rollback_reader(payload)
    assert not old.is_failure and old.summary == raw.summary
    assert old.emit_payloads == raw.emit_payloads


def test_uncertain_execution_overrides_returned_success(rollback_reader):
    result, binding = envelope(AgentResult("secret", metadata={"completed": True}))
    result = replace(result, execution=replace(result.execution, status="uncertain"))
    payload = encode_result(result)
    assert_blocked(payload, rollback_reader)
    assert restore(payload, binding).business_facts()["business_status"] == "unknown"
    payload["tool_result"]["version"] = 888
    with pytest.raises(ToolPayloadError):
        restore(payload, binding)
    with pytest.raises(ToolPayloadError):
        deserialize_tool_result(payload)


@pytest.mark.parametrize("observed", ["accepted", "unknown", "completed", "failed", "not_dispatched"])
def test_record_required_retains_authoritative_state_at_rollback(
    observed, monkeypatch, rollback_reader,
):
    from services.task_execution.mcp_writes import _result
    from services.tools import ToolPolicy, ToolResult
    from services.tools.mcp_audit import decorate_result
    from tests.test_task_execution_mcp_writes import case

    monkeypatch.setattr(get_settings(), "tool_result_payload_write_version", 0)
    _, call, context, registry, _, operation, _ = case()
    decision = ToolPolicy(registry).decide(call.name, context, call.arguments)
    assert decision.replay_requirement == "record_required"
    result = ToolResult.wrap(_result(operation.id, observed), call=call, context=context, decision=decision)
    result = decorate_result(result, registry.require(call.name))
    payload = serialize_tool_result(result)
    assert "tool_result" in payload
    recovered = restore(payload, (call, context, decision))
    assert recovered.business_facts() == result.business_facts()
    if observed in ("accepted", "unknown"):
        assert_blocked(payload, rollback_reader)
    else:
        old = rollback_reader(payload)
        assert old.is_failure == (observed != "completed")
        assert old.summary == result.raw.to_tool_content()
