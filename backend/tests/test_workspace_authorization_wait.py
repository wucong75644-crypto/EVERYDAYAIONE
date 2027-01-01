import asyncio

import pytest

from services.workspace_coordination import workspace_lock
from tests.test_tool_production_integration import setup, existing_files
from tests.tool_runtime_support import MockHandlerExecutor
from tests.test_file_target_execution import fixture


def scheduled(name):
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    agent = ScheduledTaskAgent(None, dict(id="schedule", user_id="u1", org_id="o1", prompt="test"))
    return MockHandlerExecutor(resource_access_boundary=agent._file_boundary(), tool_entrypoint="model", agent_domain="general", task_id="schedule", execution_mode="scheduled",
        allowed_tool_names={name}, tool_policy_snapshot={"version": 1, "allowed_tools": [name]})


@pytest.mark.parametrize("name", ["file_search", "code_execute"])
@pytest.mark.parametrize("warm", [False, True])
async def test_wait_for_workspace(setup, name, warm, monkeypatch):
    from services.agent.tool_result_cache import ToolResultCache
    from services.file_resources import FileTargetResolver
    from services.tools import runtime
    from contextlib import asynccontextmanager

    executor = scheduled(name)
    existing_files(setup[1], "下载/任务历史/schedule/private.csv")
    executor.handler.return_value = "private.csv"
    args = {"path": "下载/任务历史/schedule", "scope": "workspace"} if name == "file_search" else {"code": "print(1)", "description": "test"}
    cache = ToolResultCache()

    async def run(key):
        return await executor.tool_runtime.execute(name, args, call_id=key, cache=cache)

    if warm:
        first = await run("first")
        assert first.status == "success", (first.decision.reason, first.exception)
    executor.handler.reset_mock()
    waiting = asyncio.Event()

    @asynccontextmanager
    async def observed(*args, **kwargs):
        waiting.set()
        async with workspace_lock(*args, **kwargs) as waited:
            yield waited

    monkeypatch.setattr(runtime, "workspace_lock", observed)
    from contextvars import copy_context
    independent = copy_context()
    async with workspace_lock(FileTargetResolver(executor).root, write=True):
        task = asyncio.create_task(run("blocked"), context=independent)
        await asyncio.wait_for(waiting.wait(), 2)
        assert not task.done()
        executor.handler.assert_not_awaited()
        executor.db.active = False
    denied = await task
    executor.handler.assert_not_awaited()
    assert "private.csv" not in str(denied.raw)
    executor.db.active = True
    restored = await run("restored")
    assert restored.status == "success"
    assert restored.execution.cached == (warm and name == "file_search")


@pytest.mark.parametrize("change", ["member", "scope", "resource", "narrowed", "unchanged"])
@pytest.mark.parametrize("warm", [True, False])
async def test_second_inventory(setup, monkeypatch, change, warm):
    from services.tools import file_calls
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    from services.agent.tool_result_cache import ToolResultCache
    existing_files(setup[1], "下载/任务历史/schedule/a.csv")
    executor = scheduled("file_search")
    cache = ToolResultCache()
    path = "下载/任务历史/schedule/a.csv"

    async def run(key):
        return await executor.tool_runtime.execute("file_search", {"path": path, "scope": "workspace"}, call_id=key, cache=cache)

    if warm:
        assert (await run("prime")).status == "success"
        executor.handler.reset_mock()
    # A search inventory is synchronous. If lock acquisition suspended, the
    # runtime must also refresh membership, even for an otherwise reusable hit.
    from contextlib import asynccontextmanager
    from services.tools import runtime

    @asynccontextmanager
    async def queued(*args, **kwargs):
        async with workspace_lock(*args, **kwargs):
            yield True

    monkeypatch.setattr(runtime, "workspace_lock", queued)
    inventory = file_calls.PreparedFileCall._inventory
    calls = []

    def observed(*args):
        calls.append(1)
        if len(calls) == 2:
            if change == "member":
                executor.db.active = False
            elif change == "resource":
                executor.resource_access_boundary = ResourceAccessBoundary()
            elif change == "narrowed":
                executor.resource_access_boundary = ResourceAccessBoundary(
                    (ResourceRule(("list",), paths=(path,)),), "narrow", True)
            elif change == "scope":
                executor.allowed_tool_names = set()
        return inventory(*args)

    monkeypatch.setattr(file_calls.PreparedFileCall, "_inventory", observed)
    result = await run("inventory")
    assert len(calls) == 2
    if change == "unchanged":
        assert result.status == "success"
        assert result.execution.cached == warm
    else:
        assert not result.execution.cached and result.is_failure
        executor.handler.assert_not_awaited()


@pytest.mark.parametrize("name,args,count", [
    ("file_search", {"path": "下载/任务历史/schedule", "scope": "workspace"}, 5),
    ("file_search", {"path": "下载/任务历史/schedule/a.csv", "scope": "workspace"}, 5),
    ("code_execute", {"code": "print(42)", "description": "test"}, 3),
])
async def test_last_decision_owns_dispatch(setup, monkeypatch, name, args, count):
    from unittest.mock import Mock
    existing_files(setup[1], "下载/任务历史/schedule/a.csv")
    executor = scheduled(name)
    runtime = executor.tool_runtime
    decisions = []
    decide = runtime.policy.decide

    def observe(*args, **kwargs):
        decisions.append(decide(*args, **kwargs))
        return decisions[-1]

    dispatcher = runtime.service.dispatcher
    approve = Mock(wraps=dispatcher._approve)
    monkeypatch.setattr(dispatcher, "_approve", approve)
    monkeypatch.setattr(runtime.policy, "decide", observe)
    result = await runtime.execute(name, args)
    assert result.status == "success" and len(decisions) == count
    assert approve.call_args.args[-1] is decisions[-1] is result.decision
    assert executor.db.reads.count("org_members") == 1


@pytest.mark.parametrize("allowed", [False, True])
async def test_restore_bound_path(fixture, monkeypatch, allowed):
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    executor, files, _ = fixture
    executor.tool_entrypoint = "model"
    target = Path(files.workspace_root) / "uploads/restored.csv"
    executor._find_deleted_record = AsyncMock(return_value={
        "id": 123, "relative_path": "org/o1/u1/uploads/restored.csv", "oss_object_key": "mock"})
    executor._mark_restored = AsyncMock()
    executor.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("restore",), directories=(".",)),), "grant", True)
    download = Mock(side_effect=lambda key, path, **kw: Path(path).write_text("backup"))

    def inspect(key):
        if meta.call_count == 2:
            path = "uploads/restored.csv" if allowed else "else.csv"
            executor.resource_access_boundary = ResourceAccessBoundary(
                (ResourceRule(("restore",), paths=(path,)),), "grant", True)
        return SimpleNamespace(etag="version")

    meta = Mock(side_effect=inspect)
    bucket = SimpleNamespace(get_object_meta=meta, get_object_to_file=download)
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    result = await executor.tool_runtime.execute("restore_file", {"filename": "restored.csv"})
    assert meta.call_count == 2
    assert result.execution.handler_started == target.exists() == allowed
    assert download.call_count == int(allowed)


@pytest.mark.parametrize("warm", [False, True])
async def test_agent_history_search(setup, monkeypatch, warm):
    import json
    from contextlib import asynccontextmanager
    from contextvars import copy_context
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from services.agent.loop_hooks import ToolAuditHook
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.tools import runtime
    from tests.test_scheduled_task_agent_integration import FakeAdapter
    from tests.tool_runtime_support import IdentityDB

    db = IdentityDB()
    path = "下载/任务历史/schedule"
    existing_files(setup[1], path + "/private.csv")
    calls = ["prime", "blocked"] if warm else ["blocked"]
    adapter = FakeAdapter([{"tool_calls": [{"id": key, "name": "file_search",
        "args": json.dumps({"scope": "workspace", "path": path})}]} for key in calls] + [{"text": "结束"}])
    monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: SimpleNamespace(open_chat=lambda _: adapter))
    monkeypatch.setattr(ToolAuditHook, "on_tool_end", AsyncMock())
    execute = runtime.ToolRuntime.execute
    results = {}
    waiting = asyncio.Event()

    @asynccontextmanager
    async def observed(*args, **kwargs):
        waiting.set()
        async with workspace_lock(*args, **kwargs) as waited:
            yield waited

    async def run(self, *args, **kwargs):
        key = kwargs["call_id"]
        if key == "blocked":
            monkeypatch.setattr(runtime, "workspace_lock", observed)
            independent = copy_context()
            async with workspace_lock(setup[1] / "org/o1/u1", write=True):
                task = asyncio.create_task(execute(self, *args, **kwargs), context=independent)
                await asyncio.wait_for(waiting.wait(), 2)
                assert not task.done()
                db.active = False
            results[key] = await task
        else:
            results[key] = await execute(self, *args, **kwargs)
        return results[key]

    monkeypatch.setattr(runtime.ToolRuntime, "execute", run)
    task = dict(id="schedule", user_id="u1", org_id="o1", prompt="读取", timeout_sec=60,
                execution_policy=dict(version=1, allowed_tools=["file_search"], required_tools=["file_search"]))
    await ScheduledTaskAgent(db, task).execute()
    if warm:
        assert "private.csv" in str(results["prime"].model_content("tool_loop"))
    blocked = results["blocked"]
    assert not blocked.execution.handler_started and not blocked.execution.cached
    assert "private.csv" not in str(blocked.model_content("tool_loop"))
