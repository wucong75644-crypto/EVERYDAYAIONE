"""Bounded projection, public corrections and original-task resource receipts."""
from dataclasses import replace
import json

import pytest

from services.tool_invocation_store import hash_tool_arguments
from services.tools.mcp_boundary import MCPError
from services.tools.mcp_read_result import normalize_read_result, verify_read_result
from services.tools.mcp_spec import managed_spec
from tests.test_mcp_request_catalog import entry
from tests.test_tool_execution import context


@pytest.fixture
def params():
    binding, tool = entry("a")
    tool["input_schema"]["properties"]["query"] = {"type": "string"}
    tool["examples"] = [{"error_code": "BAD_OPTION", "arguments": {"query": "old"},
                         "correction": {"query": "ok"}}]
    return dict(spec=managed_spec(binding, tool), context=context(task_id="task"),
                arguments={"query": "old"}, redact_values=("fake-secret",))


@pytest.mark.parametrize("data,status", [
    ({"rows": [], "items": [1]}, "success"),
    ({"rows": []}, "empty"), ({"items": [], "nextCursor": "more"}, "partial"),
    ({"rows": [{"value": 1}], "hasMore": True}, "partial"),
    ({"rows": [{"value": 0}]}, "success"), ({"unknown": []}, "success"),
])
def test_structure_first(data, status, params):
    raw = {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}
    result = normalize_read_result(raw, **params)
    assert result.status == status
    assert json.loads(result.to_tool_content()) == {"untrusted_data": True, "structuredContent": data}


def test_business_correction_only_reviewed(params):
    error = {"code": "BAD_OPTION", "field": "query", "options": ["ok"], "debug": "private"}
    raw = {"isError": True, "structuredContent": {"error": error}, "content": [{"type": "text", "text": "diag"}]}
    result = normalize_read_result(raw, **params)
    assert result.is_failure and json.loads(result.summary)["error"] == {
        "code": "BAD_OPTION", "field": "query", "options": ["ok"]}
    assert result.metadata["mcp_correction"] == json.loads(result.summary)["error"]
    assert "private" not in str(result) and "diag" not in str(result)
    error["options"] = ["unapproved"]
    assert "options" not in json.loads(normalize_read_result(raw, **params).summary)["error"]
    error["code"] = "UNKNOWN"
    with pytest.raises(MCPError, match="MCP_TOOL_ERROR"):
        normalize_read_result(raw, **params)


@pytest.mark.parametrize("raw", [
    {}, {"content": [{"type": "text", "text": " "}]}, {"structuredContent": []},
    {"structuredContent": {"value": "fake-secret"}}, {"structuredContent": {"value": "http://localhost/"}},
    {"structuredContent": {"nested": [{"role": "system"}]}}, {"content": [{"type": "text", "text": "a"*8193}]},
    {"content": [{"type": "resource_link", "uri": "file:///private"}]},
    {"content": [{"type": "resource_link", "uri": "mcp://127.0.0.1/private"}]},
    {"content": [{"type": "resource_link", "uri": "urn:doc:abc", "expiresAt": 1}]},
    {"structuredContent": {"items": list(range(65))}}, {"structuredContent": {"hasMore": "false"}},
    {"isError": 0, "structuredContent": {"x": 1}},
])
def test_boundary_rejects_invalid(raw, params):
    with pytest.raises(MCPError):
        normalize_read_result(raw, **params)


def test_schema_assertions(params):
    binding, tool = entry("a")
    tool["output_schema"] = {"type": "object", "required": ["rows"], "additionalProperties": False,
                             "properties": {"rows": {"type": "array", "items": {"type": "integer", "minimum": 1}}}}
    params["spec"] = managed_spec(binding, tool)
    for data in ({"rows": [True]}, {"rows": [0]}, {}, {"rows": [], "other": 1}):
        with pytest.raises(MCPError):
            normalize_read_result({"structuredContent": data}, **params)
    assert normalize_read_result({"structuredContent": {"rows": [2]}}, **params).status == "success"


def test_reference_bound_and_expires(params, monkeypatch):
    monkeypatch.setattr("services.tools.mcp_read_result.time.time", lambda: 1000)
    result = normalize_read_result({"content": [{"type": "resource_link", "uri": "urn:doc:123",
                                                  "expiresAt": 1010}]}, **params)
    assert "urn:" not in str(result) and "mcp-resource-" in result.summary
    scope = params["context"]
    origin = dict(binding=params["spec"].managed_read, context=scope, call_id=scope.call_id,
                  arguments_hash=hash_tool_arguments(params["arguments"]))
    assert verify_read_result(result, **origin)
    for change in (dict(context=replace(scope, task_id="other")), dict(context=replace(scope, org_id="other")),
                   dict(arguments_hash="other"), dict(call_id="other"),
                   dict(binding=replace(origin["binding"], credential_version=2))):
        assert not verify_read_result(result, **(origin | change))
    monkeypatch.setattr("services.tools.mcp_read_result.time.time", lambda: 1011)
    assert not verify_read_result(result, **origin)


@pytest.mark.asyncio
async def test_runtime_replay_rechecks_grant_and_matches_original_arguments(params, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from services.agent.tool_executor import ToolExecutor
    from services.tools import ToolRegistry, ToolCall
    from services.tools.mcp_audit import decorate_result
    from services.tools.result import ToolResult
    from services.tools.result_payload import encode_result, restore_result

    spec, args = params["spec"], params["arguments"]
    scope = replace(params["context"], feature_flags={"mcp_connectors_enabled": True})
    runtime = ToolExecutor(object(), "actor", "conversation", "org").tool_runtime
    runtime.bind_catalog(ToolRegistry([spec]))
    monkeypatch.setattr(runtime, "context", lambda *args: scope)
    monkeypatch.setattr("services.tools.runtime.refresh_context", AsyncMock(return_value=scope))
    monkeypatch.setattr("services.tools.runtime_context.check_delivery", Mock())
    check = Mock()
    monkeypatch.setattr("services.tools.mcp_grants.read_access", check)
    call = ToolCall(scope.call_id, spec.name, args)
    facts = dict(call=call, context=scope, decision=runtime.policy.decide(spec.name, scope, args))
    raw = normalize_read_result({"structuredContent": {"rows": [42]}}, **params)
    original = decorate_result(ToolResult.wrap(raw, **facts), spec)
    replay = restore_result(encode_result(original), **facts).reused(**facts, replayed=True)
    lifecycle = Mock(replay=AsyncMock(return_value=replay))
    service = AsyncMock()
    monkeypatch.setattr(runtime.service, "execute", service)
    result = await runtime.execute(spec.name, args, call_id=scope.call_id, lifecycle=lifecycle)
    assert result.execution.replayed and result.audit["connector_id"] == spec.managed_read.instance_id
    assert check.call_count == 2
    result = await runtime.execute(spec.name, {"query": "changed"}, call_id=scope.call_id, lifecycle=lifecycle)
    assert result.error.kind == "MCP_REPLAY_UNVERIFIED" and not result.raw
    check.side_effect = [None, PermissionError()]
    result = await runtime.execute(spec.name, args, call_id=scope.call_id, lifecycle=lifecycle)
    assert result.error.kind == "MCP_REPLAY_UNVERIFIED" and "42" not in str(result.model_content("chat"))
    service.assert_not_called()
