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
def scheduled(setup, monkeypatch, tmp_path, request):
    from contextlib import ExitStack
    from core.config import get_settings
    from services.sandbox.scheduled_workspace import ScheduledWorkspace
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    agent = ScheduledTaskAgent(IdentityDB(), dict(id="schedule", user_id="u1", org_id="o1"))
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_metric", Mock())
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_knowledge", Mock())
    executor = ToolExecutor(
        IdentityDB(), "u1", "c1", "o1", agent_domain="general", task_id="schedule",
        resource_access_boundary=agent._file_boundary(),
        execution_mode=getattr(request, "param", "scheduled"), tool_entrypoint="model", allowed_tool_names={"code_execute"},
        tool_policy_snapshot={"version": 1, "allowed_tools": ["code_execute"]},
    )

    with ExitStack() as stack:
        executor.scheduled_workspace = ScheduledWorkspace(stack, executor, str(tmp_path), agent._history_directory())
        yield executor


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


@pytest.mark.parametrize("scheduled", ["scheduled", "preflight"], indirect=True)
async def test_private_workspace_and_deliveries(scheduled, km, monkeypatch):
    from pathlib import Path
    from services.sandbox.output_receipts import validate_output
    from services.file_executor import FileExecutor
    from services.agent.scheduled_evidence import verify_workspace

    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: km)
    upload = AsyncMock(return_value={"workspace_path": "下载/result.csv", "url": "https://example.invalid"})
    monkeypatch.setattr("services.file_upload.upload_to_payload", upload)
    view = scheduled.scheduled_workspace
    scheduled.scheduled_file_sources = ("下载/result.csv",)
    history = view.host / view.history / "count.csv"
    history.parent.mkdir(parents=True)
    history.write_text("before")
    (view.host / "secret.csv").write_text("secret")
    (view.host / "下载" / "unrelated.csv").write_text("other")
    (view.staging / "input.csv").write_text("a\n1\n")
    await view.prepare()
    result = await scheduled.tool_runtime.execute("code_execute", arguments(
        "assert not Path('secret.csv').exists()\n"
        "assert not Path('下载/unrelated.csv').exists()\n"
        "assert Path('下载/任务历史/schedule/count.csv').read_text() == 'before'\n"
        "data = pd.read_csv('staging/input.csv')\n"
        "Path('下载/任务历史/schedule/count.csv').write_text('after')\n"
        "data.to_csv('下载/result.csv', index=False)"), call_id="first")
    assert result.status == "success", result.raw
    assert upload.await_count == int(not view.preflight)
    assert history.read_text() == ("before" if view.preflight else "after")
    assert (view.host / "下载/result.csv").exists() == (not view.preflight)
    assert result.workspace_sources is None
    stamps = result.metadata["generated_output_digests"]
    row = {}
    await verify_workspace(scheduled.tool_runtime, [(row, None, stamps)], result.raw.emit_payloads)
    assert row["evidence"][0]["kind"] == "file"
    root = view.root if view.preflight else view.host
    (root / "下载/result.csv").write_text("changed")
    files = FileExecutor(str(root), create_root=False)
    assert validate_output(files, result.raw.emit_payloads[0], stamps) is None
    assert set(km._kernels) == {view.kernel_id}
    await km.destroy(view.kernel_id)
    assert not km._kernels


async def test_history_changed_after_prepare(scheduled):
    view = scheduled.scheduled_workspace
    path = view.host / view.history / "history.csv"
    path.parent.mkdir(parents=True)
    path.write_text("before")
    await view.prepare()
    path.write_text("new version")
    with pytest.raises(PermissionError, match="SCHEDULED_FILE_CHANGED"):
        view.check()


@pytest.mark.parametrize("key", ["user_id", "org_id", "conversation_id"])
async def test_cannot_rebind_kernel_owner(scheduled, key):
    from services.sandbox.functions import build_sandbox_executor

    args = dict(user_id=scheduled.workspace_user_id, org_id=scheduled.org_id,
                conversation_id=scheduled.conversation_id)
    args[key] = "foreign"
    with pytest.raises(PermissionError, match="SCHEDULED_SCOPE_CHANGED"):
        build_sandbox_executor(**args, scheduled_view=scheduled.scheduled_workspace)


async def test_concurrent_runs_same_schedule_are_isolated(scheduled):
    from contextlib import ExitStack
    from pathlib import Path
    from core.config import get_settings
    from core.workspace import resolve_staging_dir
    from services.sandbox.scheduled_workspace import ScheduledWorkspace

    outer = scheduled.scheduled_workspace
    key = (get_settings().file_workspace_root, *outer.identity[:3])
    staged = asyncio.Event()
    closed = asyncio.Event()

    async def work(first):
        with ExitStack() as stack:
            view = ScheduledWorkspace(stack, scheduled, key[0], outer.history)
            await view.prepare()
            assert Path(resolve_staging_dir(*key)) == view.staging
            item = view.staging / "input.txt"
            assert not item.exists()
            item.write_text(str(first))
            if first:
                staged.set()
                await asyncio.wait_for(closed.wait(), 3)
            else:
                await asyncio.wait_for(staged.wait(), 3)
            assert item.read_text() == str(first)
        assert not view.root.exists()
        assert Path(resolve_staging_dir(*key)) == outer.staging
        with pytest.raises(PermissionError):
            view.check()
        if not first:
            closed.set()
        return view.kernel_id

    ids = await asyncio.gather(work(True), work(False))
    assert len(set(ids + [outer.kernel_id])) == 3


async def test_reemit_requires_last_successful_private_version(scheduled, km, monkeypatch):
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: km)
    relative = "下载/result.csv"
    upload = AsyncMock(return_value={"workspace_path": relative, "url": "https://example.invalid"})
    monkeypatch.setattr("services.file_upload.upload_to_payload", upload)
    scheduled.scheduled_file_sources = (relative,)
    view = scheduled.scheduled_workspace
    await view.prepare()

    async def run(code, call):
        return await scheduled.tool_runtime.execute("code_execute", arguments(code), call_id=call)

    first = await run("p = Path('下载/result.csv')\np.write_text('a\\n1\\n')", "first")
    assert first.status == "success" and first.metadata["generated_output_digests"]
    repeated = await run("emit_file(str(p))", "repeat")
    assert repeated.status == "success" and repeated.metadata["generated_output_digests"] == {}
    assert upload.await_count == 2
    failed = await run("p.write_text('a\\n2\\n')\n1/0", "failed")
    assert failed.status == "error"
    assert (view.host / relative).read_text() == "a\n1\n"
    assert (view.root / relative).read_text() == "a\n2\n"
    rejected = await run("emit_file('下载/result.csv')", "reject")
    assert rejected.status == "error"
    assert upload.await_count == 2
