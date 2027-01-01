import asyncio
import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import get_settings
from core.local_db import AsyncLocalDBClient
from services.agent.tool_executor import ToolExecutor
from services.sandbox.kernel_manager import Kernel, KernelManager
from services.task_execution.operation_store import TaskOperationStore
from services.tools import ToolCall
from services.tools.catalog import build_capability_catalog
from tests.test_managed_read_boundary_postgres import managed_case, read_db, request_case

pytest_plugins = ["tests.test_content_objects_postgres"]


@pytest.mark.parametrize("change", ["revoke", "permission", "resource", "narrowed", "executor_only", "owner_only", "normal"])
async def test_managed_inventory(request_case, change, monkeypatch, tmp_path):
    from services.file_executor import FileExecutor
    from services.tools import file_calls
    from services.tools.resource_access import ResourceAccessBoundary
    case = request_case
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    root = FileExecutor(str(tmp_path), case.facts["user"], case.org).workspace_root
    from pathlib import Path
    Path(root).mkdir(parents=True, exist_ok=True)
    (Path(root) / "report.csv").write_text("a,b")
    inventory = file_calls.PreparedFileCall._inventory
    calls = []

    def observed(*args):
        calls.append(1)
        if len(calls) == 2:
            if change in {"narrowed", "executor_only", "owner_only"}:
                from services.tools.resource_access import ResourceRule
                grant = ResourceAccessBoundary(
                    (ResourceRule(("list", "read"), paths=("report.csv",)),), "narrow", True)
                # An inventory cannot be rebound to a changed scope, even when both views agree.
                if change != "owner_only":
                    case.handlers[-1]._tool_executor.resource_access_boundary = grant
                if change != "executor_only":
                    case.handlers[-1]._resource_access_boundary = grant
            elif change == "resource":
                case.handlers[-1]._tool_executor.resource_access_boundary = ResourceAccessBoundary()
            else:
                case.change(change)
        return inventory(*args)

    monkeypatch.setattr(file_calls.PreparedFileCall, "_inventory", observed)
    dispatch = AsyncMock(return_value="private")
    result = await case.run(sample=("file_search", {"path": "report.csv"}, dispatch))
    assert len(calls) == 2
    assert dispatch.await_count == int(change == "normal")
    assert ("private" in str(result.raw)) == (change == "normal")


def kernel_pipe(monkeypatch, tmp_path, change):
    for key, value in dict(sandbox_enabled=True, file_workspace_root=str(tmp_path)).items():
        monkeypatch.setattr(get_settings(), key, value)
    for name in ("_record_sandbox_metric", "_record_sandbox_knowledge"):
        monkeypatch.setattr(ToolExecutor, name, Mock())
    manager = KernelManager()
    ready = asyncio.Event()
    writes = []

    async def reply():
        if change == "kernel_timeout":
            return json.dumps(dict(id=json.loads(writes[-1])["id"], status="timeout",
                                   stdout="状态仍在，请拆分重试")).encode()
        if change == "broken":
            return b"internal-trace"
        if change == "lost":
            return b""
        return json.dumps(dict(id=json.loads(writes[-1])["id"],
            status="error" if change == "error" else "ok",
            stdout="ValueError: test" if change == "error" else "42", emit_payloads=[])).encode()

    kernel = Kernel(conversation_id="", process=SimpleNamespace(
        stdin=SimpleNamespace(write=writes.append, drain=AsyncMock()),
        stdout=SimpleNamespace(readline=reply)))
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: manager)
    monkeypatch.setattr(manager, "_is_alive", lambda k: True)
    monkeypatch.setattr(manager, "_diagnose_crash", AsyncMock(return_value="internal-trace"))

    async def start(conv, *args, **kw):
        kernel.conversation_id = conv
        manager._kernels[conv] = kernel
        ready.set()
        return True

    monkeypatch.setattr(manager, "get_or_create", start)
    return kernel, ready, writes


@pytest.fixture
def scheduled_workspace(tmp_path):
    from services.sandbox.scheduled_workspace import ScheduledWorkspace

    async def bind(stack, executor, agent):
        view = ScheduledWorkspace(stack, executor, str(tmp_path), agent._history_directory())
        executor.scheduled_workspace = view
        await view.prepare()

    return bind


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("change", ["normal", "revoke", "permission", "timeout", "cancel",
                                    "broken", "lost", "expired", "error", "kernel_timeout", "database", "steer",
                                    "construct", "disabled", "post_ok", "pause"])
async def test_kernel_boundary(read_db, monkeypatch, tmp_path, managed, change, scheduled_workspace):
    from services.tools.feedback import LeaseExpired
    call = ToolCall("original", "code_execute", {"code": "print(42)", "description": "test"})
    kernel, ready, writes = kernel_pipe(monkeypatch, tmp_path, change)
    with managed_case(read_db, monkeypatch, model_call=call) as case, ExitStack() as stack:
        f = case.facts
        db = AsyncLocalDBClient(case.dsn)
        await db.open()
        try:
            operations = TaskOperationStore(db, task_id=f["task"], execution_token=f["token"],
                                            turn_id=f["turn"], registry=build_capability_catalog())
            from services.agent.scheduled_task_agent import ScheduledTaskAgent
            agent = ScheduledTaskAgent(case.executor.db, dict(id=f["task"], user_id=f["user"], org_id=case.org))
            executor = ToolExecutor(case.executor.db, f["user"], f["conv"], case.org,
                resource_access_boundary=agent._file_boundary(),
                task_id=f["task"], execution_mode="scheduled", tool_entrypoint="model",
                execution_budget=case.executor.execution_budget, cancellation_event=case.executor.cancellation_event,
                allowed_tool_names={call.name}, tool_policy_snapshot={"version": 1, "allowed_tools": [call.name]})

            if not managed:
                await scheduled_workspace(stack, executor, agent)

            from services.conversation_state import ConversationPauseRequested
            from services.sandbox import functions
            pause = ConversationPauseRequested("pause")
            if change in {"construct", "pause"}:
                failure = pause if change == "pause" else OSError("internal-trace")
                monkeypatch.setattr(functions, "build_sandbox_executor", Mock(side_effect=failure))
            if change == "post_ok":
                failure = Mock(side_effect=OSError("internal-trace"))
                if managed:
                    monkeypatch.setattr(ToolExecutor, "_register_files_from_output", failure)
                else:
                    monkeypatch.setattr(executor.scheduled_workspace, "publish", failure)

            async def dispatch(args):
                if change == "disabled":
                    monkeypatch.setattr(get_settings(), "sandbox_enabled", False)
                return await case.handlers[-1]._tool_executor._code_execute(args)

            async def run(key):
                if managed:
                    return await case.run(sample=(call.name, dict(call.arguments), dispatch), operations=operations)
                return await executor.tool_runtime.execute(call.name, dict(call.arguments), call_id=key)

            if change in {"construct", "disabled", "pause"}:
                if change == "pause":
                    with pytest.raises(ConversationPauseRequested) as caught:
                        await run("first")
                    assert caught.value is pause
                else:
                    if change == "disabled" and not managed:
                        monkeypatch.setattr(get_settings(), "sandbox_enabled", False)
                    result = await run("first")
                    assert result.is_failure
                    if change == "construct":
                        assert result.error.kind == "TOOL_EXECUTION_FAILED"
                        assert result.outcome == "not_dispatched"
                    if managed:
                        handler = case.handlers[-1]
                        op, = handler._actor_runtime.task_execution_state.operations
                        assert op.status == "failed_before_dispatch"
                        assert case.status() == [("succeeded",)]
                        assert result.metadata["code_execution"]["phase"] == "not_started"
                        assert "internal-trace" not in str(handler._push_tool_step_update.call_args_list)
                        monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
                        replay = await run("repeat")
                        assert replay.execution.replayed and replay.outcome == result.outcome
                        assert replay.error.kind == result.error.kind
                    assert "internal-trace" not in str(result.model_content("chat"))
                assert not ready.is_set() and not writes
                return

            async with kernel.lock:
                task = asyncio.create_task(run("first"))
                done, _ = await asyncio.wait([task, asyncio.create_task(ready.wait())],
                                             timeout=4, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    pytest.fail(str(await task))
                assert ready.is_set() and not writes
                if change == "database":
                    from psycopg.errors import InsufficientPrivilege
                    monkeypatch.setattr("services.task_execution.requirement_changes.check_submission",
                                        AsyncMock(side_effect=InsufficientPrivilege("internal-trace")))
                elif change == "steer" and not managed:
                    from services.task_execution.contracts import TaskError
                    monkeypatch.setattr("services.task_execution.requirement_changes.check_submission",
                                        AsyncMock(side_effect=TaskError("TASK_USER_INPUT_CHANGED")))
                elif change == "expired":
                    monkeypatch.setattr("services.task_execution.requirement_changes.check_submission",
                                        AsyncMock(side_effect=LeaseExpired("task_lease_expired")))
                elif change == "permission" and not managed:
                    executor.allowed_tool_names = set()
                else:
                    case.change(change)
            try:
                result = await task
            except asyncio.CancelledError:
                assert change == "cancel" and not writes
                return
            sent = change in {"normal", "broken", "lost", "kernel_timeout", "error", "post_ok"}
            assert len(writes) == int(sent)
            assert kernel.next_session == ("reused" if sent else "new")
            content = str(result.model_content("chat" if managed else "tool_loop"))
            if managed:
                steps = case.handlers[-1]._push_tool_step_update.call_args_list
                assert steps
                content += str(steps)
                op, = case.handlers[-1]._actor_runtime.task_execution_state.operations
                assert op.status == ("uncertain" if change in {"broken", "lost", "kernel_timeout"} else
                                     "completed" if sent else "failed_before_dispatch")
            assert all(s not in content for s in ("internal-trace", "TASK_REVISION_SCOPE_DENIED",
                                                  "task_lease_expired", "CONTEXT:", "Traceback", "拆分", "状态仍在"))
            if change in {"broken", "lost", "kernel_timeout"}:
                assert result.error.kind == "TOOL_OUTCOME_UNKNOWN" and result.outcome == "uncertain"
                await run("repeat")
                assert len(writes) == 1
            elif change == "post_ok":
                failure.assert_called_once()
                assert result.outcome == "failed"
                if managed:
                    assert result.metadata["code_execution"]["kernel_status"] == "ok"
                await run("repeat")
                assert len(writes) == 1
            elif sent:
                assert ("ValueError" if change == "error" else "42") in content
            else:
                assert result.outcome in {"not_started", "not_dispatched"}
                if change in {"database", "steer", "expired", "timeout", "permission"}:
                    assert result.error.kind == {
                        "database": "TASK_SUBMISSION_BLOCKED", "steer": "TASK_USER_INPUT_CHANGED",
                        "expired": "TASK_LEASE_EXPIRED", "timeout": "BUDGET_EXHAUSTED",
                        "permission": "TOOL_PERMISSION_DENIED",
                    }[change]
        finally:
            await db.close()


@pytest.mark.parametrize("entry", ["chat", "direct"])
@pytest.mark.parametrize("change", ["early", "waiting", "normal"])
async def test_unmanaged_kernel_membership(request_case, tmp_path, monkeypatch, entry, change):
    from tests.test_tool_production_integration import ChatHarness, tc
    case = request_case
    f = case.facts
    kernel, ready, writes = kernel_pipe(monkeypatch, tmp_path, change)
    args = {"code": "print(42)", "description": "test"}

    async def run():
        if entry == "direct":
            executor = ToolExecutor(case.executor.db, f["user"], f["conv"], case.org, tool_entrypoint="model")
            return await executor.tool_runtime.execute("code_execute", args)
        h = ChatHarness(case.executor.db, case.org)
        h._workspace_user_id = f["user"]
        item, = await h._execute_tool_calls([tc("code_execute", args)], f["task"], f["conv"],
            f["message"], f["user"], 1, budget=case.executor.execution_budget,
            cancellation_event=case.executor.cancellation_event)
        return item[1]

    if change == "early":
        case.change("revoke")
    async with kernel.lock:
        task = asyncio.create_task(run())
        if change != "early":
            await asyncio.wait_for(ready.wait(), 3)
            assert not writes and not task.done()
            if change == "waiting":
                case.change("revoke")
    result = await task
    assert len(writes) == int(change == "normal")
    assert (result.status == "success") == (change == "normal")


async def test_scheduled_kernel_requires_workspace(request_case, tmp_path, monkeypatch):
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    case = request_case
    f = case.facts
    _, ready, writes = kernel_pipe(monkeypatch, tmp_path, "normal")
    agent = ScheduledTaskAgent(case.executor.db, dict(id=f["task"], user_id=f["user"], org_id=case.org))
    executor = ToolExecutor(case.executor.db, f["user"], f["conv"], case.org,
        resource_access_boundary=agent._file_boundary(), task_id=f["task"], execution_mode="scheduled",
        tool_entrypoint="model", allowed_tool_names={"code_execute"},
        tool_policy_snapshot={"version": 1, "allowed_tools": ["code_execute"]})
    result = await executor.tool_runtime.execute("code_execute", {"code": "print(42)", "description": "test"},
                                                 call_id="missing")
    assert result.error.kind == "TOOL_PERMISSION_DENIED"
    assert result.outcome == "not_dispatched"
    assert not ready.is_set() and not writes
