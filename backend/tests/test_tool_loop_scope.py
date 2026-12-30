"""Cross-batch safety with the real runtime and isolated service responses."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from services.agent.agent_result import AgentResult
from services.agent.execution_budget import ExecutionBudget
from services.agent.tool_loop_executor import _model_messages
from services.tools.feedback import LeaseExpired
from tests.test_tool_production_integration import loop_for, setup, tc
from tests.tool_runtime_support import MockHandlerExecutor

pytestmark = pytest.mark.asyncio


def read(query, key):
    return tc("web_search", {"query": query}, key)


def pause(task, key):
    return tc("manage_scheduled_task", {"action": "pause", "task_id": task}, key)


def scripted(monkeypatch, batches, *, text="完成", event=None):
    executor = MockHandlerExecutor(agent_domain="general", task_id="owner", permission_mode="auto",
                                   cancellation_event=event)
    loop, ctx = loop_for(executor, names=["web_search", "manage_scheduled_task"])
    loop.config = replace(loop.config, max_turns=10)
    loop._stream_one_turn = AsyncMock(side_effect=[
        (dict(enumerate(batch)), "", 1, 1, 0) for batch in batches
    ] + [({}, text, 1, 1, 0)])
    wrap = AsyncMock(return_value=None)
    monkeypatch.setattr("services.agent.stop_policy.synthesize_wrap_up", wrap)
    return loop, ctx, executor, wrap


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("rejected", [False, True])
async def test_original_dependencies_and_local_read(setup, monkeypatch, reverse, rejected):
    batch = [read("A", "a"), read("" if rejected else "B", "b"),
             read("${b.answer}", "c"), read("D", "d")]
    if reverse:
        batch.reverse()
    loop, ctx, executor, _ = scripted(monkeypatch, [batch, [read("fixed", "e")]])
    seen = []

    async def lookup(name, args):
        seen.append(args["query"])
        if args["query"] == "B":
            return AgentResult("缺少输入", status="error", error_message="请提供更多信息")
        return AgentResult("网页正文 403 forbidden 权限不足")

    executor.handler.side_effect = lookup
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert sorted(seen) == (["A", "D", "fixed"] if rejected else ["A", "B", "D", "fixed"])
    by_id = {o["tool_call_id"]: o for o in result.tool_outcomes}
    assert list(by_id) == [c["id"] for c in batch] + ["e"]
    assert by_id["c"]["dispatch"] == "not_started"
    assert by_id["a"]["business_status"] == "success"
    assert result.text == "完成"


@pytest.mark.parametrize("stage", ["uncertain", "submitted", "accepted", "confirmation_required", "completed"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_original_order_across_restart(setup, monkeypatch, stage, legacy):
    history = []
    first = pause("task-A", "a")
    loop, ctx, executor, _ = scripted(monkeypatch, [[first, pause("task-A", "again")]])
    executor.handler.return_value = AgentResult("回执", metadata={"submission_state": stage, "retryable": True})
    result = await loop.run(history, ctx.selected_tools, [], ctx)
    executor.handler.assert_awaited_once()
    assert result.tool_outcomes[1]["dispatch"] == "not_started"
    assert all("_loop_guard" not in m for m in _model_messages(history))
    history = json.loads(json.dumps(history))
    if legacy:
        for message in history:
            message.pop("_loop_guard", None)
    repeat = tc("manage_scheduled_task", {"task_id": "task-A", "action": "pause"}, "new-id")
    lookup = tc("manage_scheduled_task", {"action": "list"}, "list")
    loop, ctx, executor, _ = scripted(monkeypatch, [[repeat, lookup, pause("task-B", "b")]])
    executor.handler.return_value = AgentResult("OK")
    await loop.run(history, ctx.selected_tools, [], ctx)
    assert [c.args[1].get("task_id") for c in executor.handler.await_args_list] == [None, "task-B"]


async def test_recovery_does_not_reset_failed_action(setup, monkeypatch):
    history = []
    loop, ctx, executor, _ = scripted(monkeypatch, [
        [read("target", "1")], [read("help", "2")], [read("target", "3")],
    ])
    error = AgentResult("暂时失败", status="timeout", error_message="timeout")
    executor.handler.side_effect = [error, AgentResult("新资料"), error]
    await loop.run(history, ctx.selected_tools, [], ctx)
    assert executor.handler.await_count == 3
    loop, ctx, executor, _ = scripted(monkeypatch, [[read("target", "renamed"), read("new", "4")]])
    executor.handler.return_value = AgentResult("OK")
    await loop.run(json.loads(json.dumps(history)), ctx.selected_tools, [], ctx)
    executor.handler.assert_awaited_once_with("web_search", {"query": "new"})


@pytest.mark.parametrize("reason", ["lease", "cancel", "budget", "revoked"])
async def test_no_new_dispatch_after_stop(setup, monkeypatch, reason):
    event, budget = asyncio.Event(), ExecutionBudget(max_turns=5)
    loop, ctx, executor, wrap = scripted(monkeypatch, [[read("first", "a"), pause("task", "b")]], event=event)

    async def lookup(name, args):
        if reason == "lease":
            raise LeaseExpired("sensitive")
        if reason == "cancel":
            event.set()
        if reason == "budget":
            budget._max_wall_time = 0
        if reason == "revoked":
            executor.allowed_tool_names = set()
        return AgentResult("sensitive")

    executor.handler.side_effect = lookup
    try:
        result = await loop.run([], ctx.selected_tools, [], ctx, budget)
    except asyncio.CancelledError:
        assert reason == "cancel"
    else:
        assert result.stop_reason and "sensitive" not in result.text
        assert result.tool_outcomes[-1]["dispatch"] == "not_started"
    executor.handler.assert_awaited_once()
    loop._stream_one_turn.assert_awaited_once()
    wrap.assert_not_awaited()


@pytest.mark.parametrize("status", ["empty", "success", "timeout"])
async def test_blank_text_uses_only_receipt_states(setup, monkeypatch, status):
    loop, ctx, executor, wrap = scripted(monkeypatch, [[read("query", "one")]], text="  ")
    executor.handler.return_value = AgentResult("sensitive", status=status, error_message="sensitive")
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert not result.is_llm_synthesis and "1 项" in result.text
    assert "sensitive" not in result.text + result.failure_message
    assert not any(m["role"] == "user" for m in ctx.messages)
    executor.handler.assert_awaited_once()
    wrap.assert_awaited_once()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("stage", ["completed", "uncertain", "accepted"])
async def test_prefix_alias_does_not_repeat_write(setup, monkeypatch, reverse, stage):
    first, alias = ("taskA", "taskA-123") if reverse else ("taskA-123", "taskA")
    history = []
    loop, ctx, executor, _ = scripted(monkeypatch, [[pause(first, "first")]])
    executor.handler.return_value = AgentResult("回执", metadata={"submission_state": stage})
    await loop.run(history, ctx.selected_tools, [], ctx)
    assert "taskA" not in str([m.get("_loop_guard") for m in history])
    loop, ctx, executor, _ = scripted(monkeypatch, [[pause(alias, "alias"), pause("taskB", "other")]])
    executor.handler.return_value = AgentResult("OK")
    await loop.run(json.loads(json.dumps(history)), ctx.selected_tools, [], ctx)
    executor.handler.assert_awaited_once_with("manage_scheduled_task", {"action": "pause", "task_id": "taskB"})


@pytest.mark.parametrize("code", ["RESOURCE_AUTHORIZATION_EXPIRED", "RESOURCE_AUTHORIZATION_UNAVAILABLE"])
async def test_common_authority_stops_later_batches_and_recovery(setup, monkeypatch, code):
    from services.tools.resource_access import ResourceAccessError

    history = []
    loop, ctx, executor, wrap = scripted(monkeypatch, [[read("expired", "a"), pause("task", "b")]])
    executor.handler.side_effect = ResourceAccessError(code, "sensitive")
    result = await loop.run(history, ctx.selected_tools, [], ctx)
    assert result.stop_reason == "resource_access_blocked"
    assert result.tool_outcomes[-1]["dispatch"] == "not_started"
    executor.handler.assert_awaited_once()
    wrap.assert_not_awaited()
    loop, ctx, executor, wrap = scripted(monkeypatch, [[pause("other", "c")]])
    await loop.run(json.loads(json.dumps(history)), ctx.selected_tools, [], ctx)
    executor.handler.assert_not_awaited()
    loop._stream_one_turn.assert_not_awaited()
    wrap.assert_not_awaited()


async def test_parallel_retry_reserves_remaining_allowance(setup, monkeypatch):
    loop, ctx, executor, _ = scripted(monkeypatch, [
        [read("target", "first")], [read("help", "help")], [read("target", "x"), read("target", "y")],
    ])
    error = AgentResult("暂时失败", status="timeout", error_message="timeout")
    executor.handler.side_effect = [error, AgentResult("OK"), error]
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert executor.handler.await_count == 3
    assert result.tool_outcomes[-1]["dispatch"] == "not_started"


@pytest.mark.parametrize("change", ["resume", "update"])
async def test_new_applied_state_allows_next_change(setup, monkeypatch, change):
    def operation(key, value):
        args = {"task_id": "task-A", "action": value}
        if change == "update":
            args.update(action="update", definition={"prompt": value})
        return tc("manage_scheduled_task", args, key)

    calls = [operation("a", "pause"), operation("b", "resume"), operation("c", "pause")]
    loop, ctx, executor, _ = scripted(monkeypatch, [calls])
    executor.handler.return_value = AgentResult("OK", metadata={"submission_state": "completed"})
    await loop.run([], ctx.selected_tools, [], ctx)
    assert executor.handler.await_count == 3


async def test_mixed_read_does_not_override_explicit_no_retry(setup, monkeypatch):
    history = []
    loop, ctx, executor, _ = scripted(monkeypatch, [
        [read("blocked", "a"), read("good", "b")], [read("blocked", "x"), read("other", "c")],
    ])

    async def lookup(name, args):
        if args["query"] == "blocked":
            return AgentResult("失败", status="error", metadata={"retryable": False})
        return AgentResult("成功")

    executor.handler.side_effect = lookup
    await loop.run(history, ctx.selected_tools, [], ctx)
    assert sorted(call.args[1]["query"] for call in executor.handler.await_args_list) == ["blocked", "good", "other"]
    loop, ctx, executor, _ = scripted(monkeypatch, [[read("blocked", "restart")]])
    await loop.run(json.loads(json.dumps(history)), ctx.selected_tools, [], ctx)
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("retryable,expected", [(False, 1), (True, 2)])
async def test_serial_batches_observe_previous_non_submission(setup, monkeypatch, retryable, expected):
    calls = [pause("task-A", key) for key in ("first", "second", "third")]
    loop, ctx, executor, _ = scripted(monkeypatch, [calls])
    executor.handler.return_value = AgentResult(
        "未受理", status="error", error_message="not accepted",
        metadata={"accepted": False, "submission_state": "not_accepted", "retryable": retryable},
    )
    result = await loop.run([], ctx.selected_tools, [], ctx)
    assert executor.handler.await_count == expected
    assert [row["dispatch"] for row in result.tool_outcomes] == (
        ["started"] * expected + ["not_started"] * (3 - expected)
    )
