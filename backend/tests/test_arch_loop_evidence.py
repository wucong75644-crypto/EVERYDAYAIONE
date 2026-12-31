"""Read progress, failed dependencies and the boundaries of recovery evidence."""
import json
from unittest.mock import Mock

import pytest

from services.handlers.chat.content_tools import references_lookup
from services.tools import argument_validation
from tests.test_tool_loop_scope import AgentResult, pause, read, scripted, setup, tc


def listing(key):
    return tc("manage_scheduled_task", {"action": "list"}, key)


@pytest.mark.parametrize("token", ["${item.answer}", "{{item.answer}}"])
@pytest.mark.parametrize("slashes", [0, 1, 2, 3])
def test_reference_escaping_depends_on_decoded_parity(token, slashes):
    value = "prefix" + "\\" * slashes + token + " suffix"
    assert references_lookup({"items": [{"text": value}]}, {"item"}) is (slashes % 2 == 0)
    assert references_lookup({"text": value + token}, {"item"})


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_list_failure_is_not_a_pending_change(setup, monkeypatch, legacy):
    history = []
    loop, ctx, executor, _ = scripted(monkeypatch, [[listing("list")]])
    executor.handler.return_value = AgentResult("failure", status="error", error_message="missing")
    await loop.run(history, ctx.selected_tools, [], ctx)
    if legacy:
        for message in history:
            message.pop("_loop_guard", None)
    loop, ctx, executor, _ = scripted(monkeypatch, [[pause("task-B", "next")]])
    executor.handler.return_value = AgentResult("ok")
    await loop.run(json.loads(json.dumps(history)), ctx.selected_tools, [], ctx)
    executor.handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("advance", [True, False])
async def test_live_read_observations_ignore_audit_noise(setup, monkeypatch, advance):
    loop, ctx, executor, _ = scripted(monkeypatch, [[listing(str(i))] for i in range(5)])
    executor.handler.side_effect = [
        AgentResult("in progress", metadata={"has_more": True, "next_cursor": str(i if advance else 1),
                                             "trace_id": str(i), "timestamp": i}) for i in range(5)
    ]
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert executor.handler.await_count == (5 if advance else 2)
    assert result.stop_reason == ("" if advance else "loop_detected")


@pytest.mark.asyncio
async def test_waiting_calls_do_not_spend_bad_argument_allowance(setup, monkeypatch):
    batches = [
        [read("" if i % 2 == 0 else "${x" + str(i) + ".answer}", "q" + str(i)), listing("x" + str(i))]
        for i in range(4)
    ]
    loop, ctx, executor, _ = scripted(monkeypatch, batches + [[read("new", "end")]])
    executor.handler.return_value = AgentResult("ok", metadata={"has_more": True})
    await loop.run([], ctx.selected_tools, [], ctx)
    assert [item.args[1] for item in executor.handler.await_args_list] == [{"action": "list"}] * 4 + [{"query": "new"}]


@pytest.mark.asyncio
async def test_original_text_decoded_once_and_escaped_templates_are_literal(setup, monkeypatch):
    decode = Mock(wraps=argument_validation._decode_strict)
    monkeypatch.setattr(argument_validation, "_decode_strict", decode)
    literal = read(r"template ${example.answer} and \${other.answer}", "example")
    dependent = read("prefix {{other.answer}} suffix", "wait")
    loop, ctx, executor, _ = scripted(monkeypatch, [[literal, dependent, read("", "other")]])
    executor.handler.return_value = AgentResult("ok")
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert [item["dispatch"] for item in result.tool_outcomes] == ["started", "not_started", "not_started"]
    assert sum(item.args[0] == literal["arguments"] for item in decode.call_args_list) == 1


@pytest.mark.asyncio
async def test_steer_at_success_keeps_receipt_without_progress(setup, monkeypatch):
    loop, ctx, executor, _ = scripted(monkeypatch, [[read("before", "a")]])
    ctx.task_id = "task"
    changes = []

    async def success(*_):
        changes.append("new instruction")
        return AgentResult("ok")

    executor.handler.side_effect = success
    monkeypatch.setattr("services.websocket_manager.ws_manager.check_steer",
                        lambda *_: changes.pop() if changes else None)
    history = []
    result = await loop.run(history, ctx.selected_tools, [], ctx)
    assert result.tool_outcomes[0]["dispatch"] == "started"
    assert any(m.get("content") == "new instruction" for m in history)
    assert not loop._scope.observations and not loop._recent_calls


@pytest.mark.asyncio
async def test_mixed_invalid_saturates_per_sample_and_survives_resume(setup, monkeypatch):
    from services.handlers.chat.tool_argument_repairs import EXHAUSTED, LIMIT

    history = []
    for i in range(LIMIT + 1):
        batch = [read("", f"a{i}"), read("", f"b{i}"), listing(f"list{i}")]
        loop, ctx, executor, _ = scripted(monkeypatch, [batch])
        executor.handler.return_value = AgentResult("ok")
        await loop.run(history, ctx.selected_tools, [], ctx)
        executor.handler.assert_awaited_once_with("manage_scheduled_task", {"action": "list"})
        assert list(loop._scope.rejections.values()) == [min(i + 1, LIMIT)]
        assert sum(EXHAUSTED in m["content"] for m in history if m.get("tool_call_id") in {f"a{i}", f"b{i}"}) == (
            2 if i + 1 >= LIMIT else 0
        )
        history = json.loads(json.dumps(history))
    loop, ctx, executor, _ = scripted(monkeypatch, [[read("corrected", "fixed")]])
    executor.handler.return_value = AgentResult("ok")
    await loop.run(history, ctx.selected_tools, [], ctx)
    executor.handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [True, False])
async def test_live_task_view_excludes_poll_time_and_stale_cache(setup, monkeypatch, change):
    from types import SimpleNamespace
    from services.agent.tool_executor import ToolExecutor
    from tests.tool_runtime_support import IdentityDB

    async def task_permission(db, user_id, org_id, permission):
        return (user_id, org_id, permission) == ('u1', 'o1', 'task.view')
    monkeypatch.setattr('services.permissions.checker.check_permission', task_permission)

    class DB(IdentityDB):
        polls = 0

        def table(self, table):
            if table != "scheduled_tasks":
                return super().table(table)
            db = self

            class Query:
                def select(self, *_): return self
                def eq(self, *_): return self
                def order(self, *_, **kw): return self
                def is_(self, field, value):
                    assert (field, value) == ('archived_at', 'null')
                    return self
                def limit(self, *_): return self

                def execute(self):
                    db.polls += 1
                    status = "paused" if change and db.polls >= 2 else "active"
                    return SimpleNamespace(data=[dict(id="123456789", name="task", status=status,
                                                      next_run_at=str(db.polls))])
            return Query()

    loop, ctx, _, _ = scripted(monkeypatch, [[listing(str(i))] for i in range(5)])
    db = DB()
    loop.executor = ToolExecutor(db, "u1", "c1", "o1", agent_domain="general",
                                 task_id="owner", permission_mode="auto")
    history = []
    result = await loop.run(history, ctx.selected_tools, [], ctx)
    assert result.stop_reason == "loop_detected"
    assert db.polls == (3 if change else 2)
    assert ("已暂停" in str(history)) is change
    assert "_observation_revision" not in str(history)


def test_exhaustion_projects_only_public_host_feedback():
    from services.handlers.chat.tool_argument_repairs import EXHAUSTED, INVALID, exhausted_rejection
    from services.tools.model_contracts import ModelArgumentError, decode_model_arguments

    with pytest.raises(ModelArgumentError) as rejection:
        decode_model_arguments("web_search", '{"query":"private input"', {"properties": {"query": {}}})
    detail = json.loads(str(rejection.value))
    detail["issues"][0]["input"] = detail["debug"] = "private input"
    safe = exhausted_rejection(json.dumps(detail))
    assert "private input" not in safe
    assert exhausted_rejection(safe) == safe
    projected = json.loads(safe)
    assert projected["code"] == EXHAUSTED and projected["original_code"] == INVALID
    assert projected["allowed_fields"] == ["query"]
    assert projected["issues"][0]["character_offset"] == detail["issues"][0]["character_offset"]
    for invalid in ("private input", '["private input"]', '{"issues":["private input"]}'):
        fallback = exhausted_rejection(invalid)
        assert "private input" not in fallback
        assert json.loads(fallback)["recovery"] == {"action": "stop"}


@pytest.mark.parametrize("code", ["IMAGE_CANVAS_BINDING_INVALID", "CONTENT_SOURCE_REQUIRED"])
def test_exhaustion_preserves_source_reason(code):
    from services.handlers.chat.tool_argument_repairs import exhausted_rejection

    raw = json.dumps(dict(code=code, stage="validate", submission_state="not_dispatched"))
    projected = exhausted_rejection(raw)
    assert exhausted_rejection(projected) == projected
    result = json.loads(projected)
    assert result.get("original_code", result["code"]) == code
    assert result["recovery"] == {"action": "stop"}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    "CONTENT_DELIVERY_ARGUMENTS_INVALID", "CONTENT_DELIVERY_SCOPE_DENIED", "CONTENT_DELIVERY_ACTION_REQUIRED",
])
async def test_delivery_control_preserves_its_own_receipt_until_limit(code):
    from services.handlers.chat import tool_argument_repairs as repairs
    from tests.test_delivery_finish import delivery, finish_call, open_case

    runtime, _, _, request, _ = await open_case()
    detail = {"ok": False, "code": code, "message": "收尾校验未通过"}
    if code != "CONTENT_DELIVERY_SCOPE_DENIED":
        detail["delivery"] = delivery.receipt(runtime, request)
    if code == "CONTENT_DELIVERY_ACTION_REQUIRED":
        detail["pending_action"] = {"stage": "save_unconfirmed"}
    for turn in range(1, repairs.LIMIT + 1):
        call = finish_call(runtime, request, f"control-{turn}")
        result = repairs.control_failure(runtime, request, call, detail)
        if turn < repairs.LIMIT:
            assert result == {**detail, "stopped": False}
        else:
            assert result["stopped"] and result["code"] == repairs.EXHAUSTED
            assert result["original_code"] == code and result["recovery"] == {"action": "stop"}
            assert "stage" not in result and "submission_state" not in result
            for key in ("delivery", "pending_action"):
                assert (key in result) == (key in detail)
                assert result.get(key) == detail.get(key)
        checkpoint = runtime.checkpoint_base
        checkpoint[repairs.KEY] = json.loads(json.dumps(checkpoint[repairs.KEY]))
