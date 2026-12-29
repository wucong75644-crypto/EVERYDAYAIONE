"""Scheduled sandbox dispatch through the real handler and workspace lock."""
import asyncio
import hashlib
from unittest.mock import AsyncMock, Mock

import pytest

from tests.kernel_fixtures import empty_kernel_manager, kernel_dependencies, km  # noqa: F401

from services.agent.tool_executor import ToolExecutor
from services.agent.tool_result_cache import ToolResultCache
from tests.test_tool_production_integration import setup, loop_for, tc
from tests.tool_runtime_support import IdentityDB


@pytest.fixture
def scheduled(setup, monkeypatch):
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_metric", Mock())
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_knowledge", Mock())
    return ToolExecutor(
        IdentityDB(), "u1", "c1", "o1", agent_domain="general", task_id="schedule",
        execution_mode="scheduled", tool_entrypoint="model", allowed_tool_names={"code_execute"},
        tool_policy_snapshot={"version": 1, "allowed_tools": ["code_execute"]},
    )


def arguments(code, description="计算"):
    return {"code": code, "description": description}


@pytest.mark.parametrize("state", ["timeout", "interrupted", "crashed", "lost_reply", "error"])
@pytest.mark.parametrize("parallel", [False, True])
async def test_failed_kernel_code_is_not_resent(scheduled, monkeypatch, state, parallel):
    async def execute(conversation, code, timeout, *, before_dispatch, response_observer):
        await before_dispatch()
        await asyncio.sleep(0)
        if state not in ("crashed", "lost_reply"):
            response_observer(dict(request_id="local", status=state,
                                   code_sha256=hashlib.sha256(code.encode()).hexdigest()))
        return ("error" if state == "lost_reply" else state), "fixture", []

    manager = Mock(get_or_create=AsyncMock(return_value=True), execute=AsyncMock(side_effect=execute))
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: manager)
    loop, ctx = loop_for(scheduled)
    calls = [tc("code_execute", arguments("print(1)", label), label) for label in ("original", "again")]
    results = []
    for batch in ([calls] if parallel else [[call] for call in calls]):
        await loop._execute_tools(batch, ctx.selected_tools, "", ctx)
        results.extend(item[1] for item in loop._turn_tool_outcomes)
    first, second = results
    assert manager.execute.await_count == 1
    assert first.is_failure and first.execution.handler_started
    if not parallel:
        # The cross-turn host guard fires *before* ToolRuntime. Independently
        # probe the lower-level guard, retaining its exact rejection contract.
        assert second is None and loop._turn_tool_outcomes[-1][2] == "not_dispatched"
        assert loop._turn_receipts[id(calls[-1])]["dispatch"] == "not_started"
        assert "未重复派发" in loop._replies["again"]["content"]
        second = await scheduled.tool_runtime.execute("code_execute", arguments("print(1)"), call_id="replay")
        assert manager.execute.await_count == 1
    assert not second.execution.handler_started and not second.execution.cached
    if state == "error":
        assert first.outcome == "failed" and second.error.kind == "TOOL_DUPLICATE_INVOCATION"
    else:
        assert first.outcome == "uncertain" and second.error.kind == "TOOL_PREVIOUS_UNCERTAIN"
        changed = await scheduled.tool_runtime.execute("code_execute", arguments("print(2)"), call_id="changed")
        assert changed.error.kind == "TOOL_PREVIOUS_UNCERTAIN" and manager.execute.await_count == 1


async def test_cancel_during_kernel_dispatch_blocks_queued_call(scheduled, monkeypatch):
    started = asyncio.Event()

    async def execute(*args, before_dispatch, **kwargs):
        await before_dispatch()
        started.set()
        await asyncio.Event().wait()

    manager = Mock(get_or_create=AsyncMock(return_value=True), execute=AsyncMock(side_effect=execute))
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: manager)
    run = scheduled.tool_runtime.execute
    first = asyncio.create_task(run("code_execute", arguments("print(1)"), call_id="first"))
    await asyncio.wait_for(started.wait(), 3)
    second = asyncio.create_task(run("code_execute", arguments("print(1)"), call_id="second"))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    blocked = await asyncio.wait_for(second, 3)
    assert blocked.error.kind == "TOOL_PREVIOUS_UNCERTAIN" and manager.execute.await_count == 1


async def test_real_kernel_partial_effect_and_corrected_code(scheduled, km, monkeypatch):
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: km)
    real_start = km.get_or_create
    monkeypatch.setattr(km, "get_or_create", AsyncMock(return_value=False))
    cache = ToolResultCache()

    async def run(code, identity):
        return await scheduled.tool_runtime.execute("code_execute", arguments(code), call_id=identity, cache=cache)

    unavailable = await run("items = []", "unavailable")
    assert unavailable.outcome == "not_dispatched"
    monkeypatch.setattr(km, "get_or_create", real_start)
    assert (await run("items = []", "ready")).status == "success"
    code = "items.append(1)\n1/0"
    assert (await run(code, "original")).outcome == "failed"
    assert (await run(code, "duplicate")).error.kind == "TOOL_DUPLICATE_INVOCATION"
    corrected = await run("print(len(items))", "corrected")
    assert corrected.status == "success"
    assert corrected.raw.metadata["kernel_session"] == "reused"
    assert corrected.raw.summary.strip().splitlines() == ["已复用当前内核。", "1"]
