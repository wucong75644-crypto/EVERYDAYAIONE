"""Real local entrypoints, frozen provider response and a disposable workspace."""
import hashlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from services.agent.scheduled_evidence import source_key
from services.agent.tool_executor import ToolExecutor
from services.agent.web_search.contracts import SearchResponse, SearchSource
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
from tests.test_tool_production_integration import setup, loop_for, tc  # noqa: F401
from tests.tool_runtime_support import IdentityDB, sampled_attempt


def scheduled(tool, *, mode="scheduled"):
    return ToolExecutor(
        IdentityDB(), "u1", "c1", "o1", agent_domain="general", task_id="schedule",
        execution_mode=mode, tool_entrypoint="model", allowed_tool_names={tool},
        tool_policy_snapshot={"version": 1, "allowed_tools": [tool]},
        resource_access_boundary=ResourceAccessBoundary(
            (ResourceRule(("list", "read"), directories=("private",)),), "scheduled_task_resources", True),
    )


async def finish(loop, ctx, call):
    row = loop._turn_receipts[id(call)]
    result = await loop._finalize("ok", 0, 0, True, ctx, tool_outcomes=[row])
    return result.tool_outcomes[0]


@pytest.mark.parametrize("stale", [False, True])
async def test_file_location_is_scoped_versioned_and_not_a_read(setup, stale):
    _, folder = setup
    path = folder / "org/o1/u1/private/source.csv"
    path.parent.mkdir(parents=True)
    path.write_text("fixed")
    loop, ctx = loop_for(scheduled("file_search"))
    call = tc("file_search", {"path": "source.csv", "scope": "workspace"})
    await loop._execute_tools([call], ctx.selected_tools, "", ctx)
    if stale:
        path.write_text("changed")
    row = await finish(loop, ctx, call)
    assert row["business_status"] == "success"
    if stale:
        assert "evidence" not in row
    else:
        item, = row["evidence"]
        assert item["kind"] == "source" and item["source"] == source_key("private/source.csv")
        assert item["revision"] and "source.csv" not in json.dumps(row)


async def test_web_sources_come_from_provider_not_query(setup, monkeypatch):
    urls = ["https://a.example/path", "https://b.example/path"]
    answer = SearchResponse("result", sources=tuple(SearchSource("ref", url) for url in urls))
    monkeypatch.setattr("services.agent.web_search.service.search_web", AsyncMock(return_value=answer))
    loop, ctx = loop_for(scheduled("web_search"))
    call = tc("web_search", {"query": "https://wrong.example"})
    await loop._execute_tools([call], ctx.selected_tools, "", ctx)
    row = await finish(loop, ctx, call)
    assert [item["source"] for item in row["evidence"]] == list(map(source_key, urls))
    assert "https://" not in json.dumps(row)


async def test_builtin_only_last_consumed_hosted_attempt(setup):
    from services.adapters.types import StreamChunk
    from services.model_tool_offer import _snapshot
    loop, ctx = loop_for(scheduled("web_search"))

    async def stream(**kwargs):
        for name in ["old", "current"]:
            attempt = sampled_attempt([])
            attempt.attempt_id = name
            attempt.tool_offer = _snapshot({"tools": [{"type": "web_search"}]}, "fixture", "sdk_response", (0,))
            yield StreamChunk(attempt_context=attempt, builtin_tool_event=dict(
                id="event", name="web_search", status="completed", sources=[{"url": f"https://{name}.example"}]))
        yield StreamChunk(content="text", attempt_context=attempt)
    loop.adapter.stream_chat = stream
    row, = (await loop.run([], [], [], ctx)).tool_outcomes
    assert row["attempt_verified"] is True and row["attempt_id"] == "current"
    item, = row["evidence"]
    assert item["kind"] == "source" and item["source"] == source_key("https://current.example")


@pytest.fixture
def private_preflight(setup):
    from contextlib import ExitStack
    from services.sandbox.scheduled_workspace import ScheduledWorkspace
    owner = scheduled("code_execute", mode="preflight")
    history = "下载/任务历史/schedule"
    owner.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("list", "read"), directories=(history,)),), "scheduled_task_resources", True)
    with ExitStack() as stack:
        owner.scheduled_workspace = ScheduledWorkspace(stack, owner, setup[1], history)
        yield owner


@pytest.mark.parametrize("case", ["new", "old", "fake", "deleted", "changed", "foreign", "touch", "link"])
async def test_generated_workbook_must_survive_same_call_and_terminal_checks(setup, monkeypatch, case, private_preflight):
    from openpyxl import Workbook, load_workbook
    _, folder = setup
    path = private_preflight.scheduled_workspace.root / "下载/receipt.xlsx"

    def create():
        book = Workbook()
        book.active["B1"] = 42
        book.save(path)
    if case in ("old", "touch"):
        create()

    async def execute(conversation, code, timeout, *, before_dispatch, response_observer):
        await before_dispatch()
        if case == "touch":
            path.touch()
        elif case == "link":
            create()
            other = folder / "other.xlsx"
            path.rename(other)
            path.symlink_to(other)
        elif case == "fake":
            path.write_text("not a workbook")
        elif case != "old":
            create()
        response_observer(dict(request_id="local", status="ok",
                               code_sha256=hashlib.sha256(code.encode()).hexdigest()))
        return "ok", "report", [dict(kind="file", name=path.name, path=relative, size=path.stat().st_size)]

    manager = Mock(get_or_create=AsyncMock(return_value=True), execute=AsyncMock(side_effect=execute))
    monkeypatch.setattr("services.sandbox.kernel_manager.get_kernel_manager", lambda: manager)
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_metric", Mock())
    monkeypatch.setattr(ToolExecutor, "_record_sandbox_knowledge", Mock())
    relative = "下载/receipt.xlsx" if case != "foreign" else "../u2/下载/receipt.xlsx"
    upload = AsyncMock(return_value=dict(url="https://cdn.test/f", workspace_path=relative))
    monkeypatch.setattr("services.file_upload.upload_to_payload", upload)
    loop, ctx = loop_for(private_preflight)
    loop.executor.scheduled_file_sources = (relative,)
    call = tc("code_execute", {"code": "print(1)", "description": "write"})
    await loop._execute_tools([call], ctx.selected_tools, "", ctx)
    assert manager.execute.await_count == 1
    if case == "deleted":
        path.unlink()
    elif case == "changed":
        path.write_text("changed")
    row = await finish(loop, ctx, call)
    if case in ("link", "foreign"):
        # 越界链接在上传之前即被工作区校验拒绝。
        upload.assert_not_awaited()
        assert row["dispatch"] == "started" and row["business_status"] == "error"
        assert "evidence" not in row
        return
    upload.assert_not_awaited()
    assert not (folder / "org/o1/u1/下载/receipt.xlsx").exists()
    assert row["business_status"] == "success"
    if case != "new":
        assert "evidence" not in row
    else:
        item, = row["evidence"]
        assert item["format"] == "xlsx" and item["fresh"] is True
        assert item["kind"] == "file" and item["source"] == source_key(relative)
        assert load_workbook(path).active["B1"].value == 42
        assert "receipt.xlsx" not in json.dumps(row)


def test_only_approved_existing_file_is_fingerprinted(tmp_path):
    from services.sandbox.output_receipts import output_versions, generated_outputs
    root = tmp_path / "custom"
    root.mkdir()
    approved = root / "current.csv"
    other = root / "old.csv"
    approved.write_bytes(b"one")
    other.write_bytes(b"one")
    snapshot = output_versions(tmp_path, root, [other.name, approved.name], ("custom/current.csv",))
    assert snapshot[other.name][1] is None and snapshot[approved.name][1]
    payload = dict(kind="file", workspace_path="custom/current.csv", name=approved.name, size=3)
    approved.touch()
    assert not generated_outputs(tmp_path, root, snapshot, [payload])
    approved.write_bytes(b"two")
    assert len(generated_outputs(tmp_path, root, snapshot, [payload])) == 1


@pytest.mark.parametrize("mode", ["production", "preflight"])
@pytest.mark.parametrize("other", [[], ["file_search"], ["code_execute"]])
async def test_retired_tool_snapshot_never_falls_back_to_other_tools(setup, monkeypatch, mode, other):
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    tools = ["file_analyze", *other]
    task = dict(id="schedule", user_id="u1", org_id="o1", prompt="分析历史",
                execution_policy=dict(version=1, allowed_tools=tools))
    gateway = Mock()
    monkeypatch.setattr("services.model_gateway.get_model_gateway", gateway)
    result = await ScheduledTaskAgent(IdentityDB(), task, execution_mode=mode).execute()
    assert result.status == "error" and result.error_message == "execution_authorization_unavailable"
    gateway.assert_not_called()
    assert task["execution_policy"]["allowed_tools"] == ["file_analyze", *other]
