"""Tool errors across the live consumers and both sides of replay."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import psycopg
import pytest

from services.file_resources import FileTargetError
from services.task_execution.contracts import TaskError
from services.tool_invocation_store import deserialize_tool_result
from services.tools.feedback import BudgetExhausted, LeaseExpired
from services.tools.mcp_boundary import MCPError, MCPTimeoutError
from services.tools.resource_access import ResourceAccessError
from services.tools.result import ToolResult, UncertainToolInvocationError
from services.tools.result_payload import encode_result
from tests.test_tool_production_integration import invoke, setup, tc
from tests.test_tool_result_persistence_06 import envelope, restore
from tests.tool_runtime_support import MockHandlerExecutor

PRIVATE = "PL/pgSQL CONTEXT: SELECT private_arg FROM private_table"


def failure(error, started):
    _, binding = envelope("unused")
    call, context, decision = binding
    return ToolResult.from_exception(error, call=call, context=context, decision=decision,
                                     handler_started=started), binding


@pytest.mark.parametrize("error,started,code", [
    (psycopg.errors.InsufficientPrivilege(PRIVATE), False, "TASK_SUBMISSION_BLOCKED"),
    (psycopg.errors.InsufficientPrivilege(PRIVATE), True, "TOOL_EXECUTION_FAILED"),
    (TaskError("VIDEO_ACCEPTANCE_UNCONFIRMED"), True, "TOOL_ACCEPTANCE_UNKNOWN"),
    (TaskError("TASK_USER_INPUT_CHANGED"), False, "TASK_USER_INPUT_CHANGED"),
    (RuntimeError("TASK_USER_INPUT_CHANGED"), False, "TOOL_EXECUTION_FAILED"),
    (TimeoutError("task_lease_expired"), True, "TOOL_TIMEOUT"),
    (UncertainToolInvocationError(PRIVATE), False, "TOOL_PREVIOUS_UNCERTAIN"),
])
def test_exception_boundaries(error, started, code):
    result, binding = failure(error, started)
    assert result.exception is error
    payload = encode_result(result.with_model_content("tool_loop", PRIVATE))
    assert PRIVATE not in json.dumps(payload)
    for view in (result, restore(payload, binding)):
        assert view.error.kind == code
        assert PRIVATE not in view.error.message
        assert code in view.model_content("chat") == view.model_content("tool_loop")
        assert code in view.legacy_persistence_value()["summary"]
        if started or isinstance(error, UncertainToolInvocationError):
            assert view.execution.status == "uncertain"
            assert "不要重复" in view.display["text"]


@pytest.mark.parametrize("error", [
    ResourceAccessError("RESOURCE_ACTION_DENIED", "请核对权限。", scope="workspace"),
    FileTargetError("RESOURCE_NOT_FOUND", "请重新定位。"), MCPError("MCP_AUTH_FAILED"), MCPTimeoutError(),
])
def test_typed_failure_retains_recovery(error):
    result, binding = failure(error, False)
    replay = restore(encode_result(result), binding)
    assert replay.error == result.error and replay.error.kind == error.code
    assert result.model_content("chat") == replay.model_content("chat")


@pytest.mark.parametrize("error", [TimeoutError(PRIVATE), psycopg.errors.InsufficientPrivilege(PRIVATE)])
def test_untrusted_legacy_exception(error):
    result, binding = failure(error, True)
    payload = encode_result(result)
    old = payload["tool_result"]
    old.pop("public_error_code")
    old["error"].update(kind=type(error).__name__, message=PRIVATE)
    old["model_overrides"] = {"chat": PRIVATE, "tool_loop": PRIVATE}
    replay = restore(payload, binding)
    assert PRIVATE not in str(encode_result(replay))
    assert PRIVATE not in deserialize_tool_result(payload).summary
    assert replay.execution.status == "uncertain" and "不要重复" in replay.model_content("chat")
    success, binding = envelope(PRIVATE)
    assert restore(encode_result(success), binding).model_content("chat") == PRIVATE


@pytest.mark.parametrize("entry", ["chat", "loop"])
@pytest.mark.parametrize("raw", [
    '["private_arg"]', 'null', '{"private_arg":',
    '{"private_arg":{"nested":1]}', '{"note":"private_arg","query":',
])
async def test_invalid_object_does_not_break_batch(setup, monkeypatch, entry, raw):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor.handler.return_value = "done"
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'ecom_image_planning_enabled', True)
    bad = dict(tc("plan_ecommerce_images"), arguments=raw)
    rejected, ok = await invoke(entry, executor, [bad, tc("web_search", {"query": "x"}, "next")], monkeypatch,
                                ecom_workflow_bound=True)
    if entry == "chat":
        assert rejected.execution.status == "not_started"
        rejected, ok = rejected.model_content("chat"), ok.model_content("chat")
    detail = json.loads(rejected)
    assert detail["code"] == "MODEL_TOOL_ARGUMENTS_INVALID"
    assert detail["submission_state"] == "not_dispatched"
    issue, = detail["issues"]
    assert issue["path"] == "$" and "excerpt" not in issue
    assert "private_arg" not in rejected and "done" in ok
    executor.handler.assert_awaited_once()


@pytest.mark.parametrize("prefix", ["正文", "\ud800"])
def test_syntax_issue_preserves_location_without_echoing_input(prefix):
    from services.task_execution.reference_boundary import ArgumentSyntaxError
    from services.tools.argument_validation import decode_tool_arguments
    from services.tools.model_contracts import decode_model_arguments, ModelArgumentError

    raw = '{"private_arg":{"note":"' + prefix + '","query":'
    with pytest.raises(ValueError) as caught:
        decode_tool_arguments(raw)
    boundary = ArgumentSyntaxError(raw, caught.value, "web_search")
    with pytest.raises(ModelArgumentError) as rejected:
        decode_model_arguments("web_search", raw)
    issue, = json.loads(str(rejected.value))["issues"]
    assert boundary.issues == [issue]
    assert issue["character_offset"] == len(raw)
    assert issue["utf8_byte_offset"] == (len(raw.encode()) if prefix == "正文" else None)
    assert issue["reason"] and issue["path"] == "$"
    assert "private_arg" not in str(rejected.value) and "excerpt" not in issue


@pytest.mark.parametrize("error,code", [
    (LeaseExpired(PRIVATE), "TASK_LEASE_EXPIRED"), (BudgetExhausted(PRIVATE), "BUDGET_EXHAUSTED"),
    (TimeoutError(PRIVATE), "TOOL_TIMEOUT"),
])
async def test_agent_second_projection(setup, monkeypatch, error, code):
    executor = MockHandlerExecutor(agent_domain="general")
    if type(error) is TimeoutError:
        executor.handler.side_effect = error
    else:
        monkeypatch.setattr(executor.tool_runtime, "execute", AsyncMock(side_effect=error))
    content, = await invoke("loop", executor, [tc("generate_video", {"prompt": "x"})], monkeypatch)
    assert code in content and PRIVATE not in content and "缩小查询范围" not in content
    if type(error) is TimeoutError:
        assert "不要重复" in content
        executor.handler.assert_awaited_once()
    else:
        assert "未执行" in content
        executor.handler.assert_not_awaited()


def test_explicit_permission_denial():
    _, (call, context, decision) = envelope("unused")
    result = ToolResult.not_executed(call=call, context=context, decision=replace(
        decision, outcome="deny", reason="business_permission_required:private_permission"))
    assert result.error.kind == "TOOL_PERMISSION_DENIED"
    assert "private_permission" not in str(encode_result(result))


@pytest.mark.parametrize("name", [
    "web_search", "file_analyze", "prepare_skill_draft", "plan_ecommerce_images",
])
async def test_same_scope_check_same_feedback(setup, monkeypatch, name):
    from core.config import get_settings
    for flag in ("skill_catalog_enabled", "skill_chat_creation_enabled", "ecom_image_planning_enabled"):
        monkeypatch.setattr(get_settings(), flag, True)
    call = tc(name, {"query": "x", "actor_user_id": "private_actor"})
    outputs = []
    for entry in ("chat", "loop"):
        executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
        result, = await invoke(entry, executor, [call], monkeypatch, ecom_workflow_bound=name == "plan_ecommerce_images")
        outputs.append(result.model_content("chat") if entry == "chat" else result)
        executor.handler.assert_not_awaited()
    assert outputs[0] == outputs[1]
    assert "TOOL_ARGUMENT_SCOPE_DENIED" in outputs[0] and "private_actor" not in outputs[0]
    other, _ = failure(PermissionError("tool_scope_mismatch: 工具未执行"), False)
    assert other.error.kind == "TOOL_EXECUTION_FAILED"


def test_rollback_shell_never_replays_diagnostic_as_success():
    result, binding = failure(LeaseExpired(PRIVATE), False)
    current = restore({"kind": "json", "value": result.legacy_persistence_value()}, binding)
    assert current.is_failure and current.error.kind == "TASK_LEASE_EXPIRED"
    assert current.outcome == "not_started"
    old = restore({"kind": "json", "value": {"kind": "error", "summary": PRIVATE}}, binding)
    assert old.is_failure and old.outcome == "uncertain"
    assert PRIVATE not in str(old.model_content("chat"))


async def test_pause_propagates_in_both_consumers(setup, monkeypatch):
    from services.conversation_state import ConversationPauseRequested
    for entry in ("chat", "loop"):
        executor = MockHandlerExecutor(agent_domain="general")
        executor.handler.side_effect = ConversationPauseRequested()
        with pytest.raises(ConversationPauseRequested):
            await invoke(entry, executor, [tc("web_search", {"query": "x"})], monkeypatch)
        executor.handler.assert_awaited_once()
