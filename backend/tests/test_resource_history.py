"""Live file resolution and persisted receipts have different retry authority."""
from dataclasses import replace

import pytest

from services.agent.file_id import compute_fid
from services.agent.stop_policy import ResultClass, classify_tool_result
from services.agent.tool_result_cache import reusable_result
from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
from services.tools import ToolCall
from services.tools.result_payload import encode_result, restore_result
from tests.test_file_target_execution import fixture
from tests.test_resource_scope_continuity import empty, reference


@pytest.mark.parametrize("case, code", [
    ("path", "RESOURCE_NOT_FOUND"),
    ("id", "RESOURCE_NOT_FOUND"),
    ("directory", "RESOURCE_NOT_FILE"),
    ("changed", "RESOURCE_CHANGED"),
    ("conflicting", "RESOURCE_SELECTOR_CONFLICT"),
])
async def test_resource_receipt_cannot_authorize_reselection(fixture, case, code):
    e, _, create = fixture
    empty(e)
    args = {"files": ["report.csv"]}
    if case == "id":
        args = {"file_ids": [compute_fid(e.org_id, "gone.csv")]}
    elif case == "directory":
        create("one/folder.csv/data.csv")
        args["files"] = ["one/folder.csv"]
    elif case == "conflicting":
        original = create("selected.csv")
        other = create("other.csv")
        from services.file_resources import FileTargetResolver
        args = {"resource_refs": [FileTargetResolver(e).reference(original)], "files": [other.name]}
    elif case == "changed":
        path = create("report.csv")
        found = await e.execute("file_search", {"scope": "workspace", "keyword": "report.csv"})
        args = {"resource_refs": [reference(found.summary)]}
        path.write_text("updated contents")

    live = await e.tool_runtime.execute("file_delete", args, call_id="old")
    assert live.error.kind == code
    binding = dict(call=ToolCall("old", "file_delete", live.audit["args"]),
                   context=e.tool_runtime.context(), decision=live.decision)
    payload = encode_result(live)
    restored = restore_result(payload, **binding)
    assert classify_tool_result(live, "error") == ResultClass.RETRYABLE
    assert restored.model_content("tool_loop") == live.model_content("tool_loop")
    assert not reusable_result(restored)
    assert restored.chargeable_tokens == live.chargeable_tokens == 0
    from services.tools.result_payload import ToolPayloadError
    with pytest.raises(ToolPayloadError, match="tool_payload_origin_mismatch"):
        ActorToolLifecycle._replayed(payload, **{**binding, "call": ToolCall("other", "file_delete", live.audit["args"])})
    with pytest.raises(PermissionError, match="ACTOR_TOOL_INVOCATION_RESULT_NOT_COMPLETED"):
        ActorToolLifecycle._replayed(payload, **binding)
    e._handlers["file_delete"].assert_not_awaited()
    assert classify_tool_result(restored, "error") == ResultClass.FATAL
    for message in ("", "try another file", "权限不足", "not found", "请提供文件"):
        error = replace(live.error, message=message)
        assert classify_tool_result(replace(live, error=error), "error") == ResultClass.RETRYABLE
        assert classify_tool_result(replace(restored, error=error), "error") == ResultClass.FATAL


async def test_resource_recovery_requires_consistent_current_evidence(fixture):
    e, _, _ = fixture
    empty(e)
    live = await e.tool_runtime.execute("file_search", {"path": "permission.csv", "scope": "workspace"})
    assert classify_tool_result(live, "error") == ResultClass.RETRYABLE
    error = replace(live.error, message="try again")
    for invalid in (
        replace(live, exception=None),
        replace(live, exception=RuntimeError(), error=error),
        replace(live, error=None),
        replace(live, status="timeout"),
        replace(live, error=replace(error, kind="RESOURCE_CHANGED")),
        replace(live, audit={**live.audit, "origin": live.audit}),
        *(replace(live, error=replace(error, retry_context=hints)) for hints in (
            None, "search_again", {}, {"recovery_action": "select_scope"},
            {"recovery_action": "search_again", "effective_scope": "current"},
        )),
        *(replace(live, execution=replace(live.execution, **flags)) for flags in (
            {"cached": True}, {"replayed": True}, {"handler_started": True}, {"attempts": 1},
            {"cancelled": True}, {"status": "uncertain"},
        )),
    ):
        assert classify_tool_result(invalid, "error") == ResultClass.FATAL
    e._handlers["file_search"].assert_not_awaited()


async def test_legacy_receipt_without_public_code_keeps_generic_failure_contract(fixture):
    e, _, _ = fixture
    empty(e)
    result = await e.tool_runtime.execute("file_search", {"path": "report.csv", "scope": "workspace"})
    payload = encode_result(result)
    payload["tool_result"].pop("public_error_code")
    old = restore_result(payload, call=ToolCall("old", "file_search", {}),
                         context=e.tool_runtime.context(), decision=result.decision)
    assert old.error.kind == "TOOL_EXECUTION_FAILED"
    assert old.error.retry_context is None
    assert "report.csv" not in old.model_content("chat")
    assert not reusable_result(old)


@pytest.mark.parametrize("case", ["correct", "repeat", "ambiguous"])
async def test_scheduled_live_selection_before_unique_target(fixture, monkeypatch, case):
    from unittest.mock import AsyncMock

    from services.agent.execution_budget import ExecutionBudget
    from tests.test_resource_scope_continuity import grant
    from tests.test_tool_production_integration import loop_for, tc

    e, _, create = fixture
    empty(e)
    create("y.csv")
    create("z.csv")
    e.execution_mode, e.task_id = "scheduled", "task1"
    e.allowed_tool_names = {"file_search"}
    e.tool_policy_snapshot = {"version": 1, "allowed_tools": ["file_search"]}
    e.resource_access_boundary = grant(directories=(".",))
    loop, ctx = loop_for(e)
    monkeypatch.setattr("services.agent.stop_policy.synthesize_wrap_up", AsyncMock(return_value="stop"))
    good = {"scope": "workspace", "path": "y.csv"}
    bad = {"scope": "workspace", "path": "missing.csv"}
    if case == "ambiguous":
        create("one/x.csv")
        create("two/x.csv")
        bad = {"scope": "workspace", "path": "x.csv"}
    choices = [bad, bad, good] if case == "repeat" else [bad, good]
    loop._stream_one_turn = AsyncMock(side_effect=[
        ({0: tc("file_search", args, str(i))}, "", 1, 1, 1) for i, args in enumerate(choices)
    ] + [({}, "done", 1, 1, 1)])
    result = await loop.run([], e.tool_runtime.advertised(), [], ctx, ExecutionBudget(max_turns=8))
    first = next(m["content"] for m in ctx.messages if m["role"] == "tool")
    assert ("RESOURCE_AMBIGUOUS" if case == "ambiguous" else "RESOURCE_NOT_FOUND") in first
    if case == "correct":
        assert result.text == "done"
        e._handlers["file_search"].assert_awaited_once()
    else:
        assert result.stop_reason == ("resource_access_blocked" if case == "repeat" else "wrap_up_failure")
        assert loop._stream_one_turn.await_count == (2 if case == "repeat" else 1)
        e._handlers["file_search"].assert_not_awaited()
