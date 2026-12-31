"""Real file handlers through production entrances, with only external IO mocked."""
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.tool_executor import ToolExecutor
from services.file_executor import FileExecutor
from services.file_resources import FileTargetResolver, FileTargetError
from services.workspace_coordination import workspace_lock
from tests.tool_runtime_support import IdentityDB
from tests.test_tool_production_integration import invoke, tc


async def test_complete_model_loop_carries_discovered_reference(fixture):
    from tests.test_tool_production_integration import loop_for
    from services.agent.execution_budget import ExecutionBudget
    e, _, create = fixture
    target = create("uploads/report | final.csv")
    loop, ctx = loop_for(e)
    turns = 0
    async def model_turn(*_):
        nonlocal turns
        turns += 1
        if turns == 1:
            return ({0: tc("file_search", {"keyword": "report |", "scope": "workspace"}, "search")}, "", 1, 1, 1)
        if turns == 2:
            output = next(m["content"] for m in ctx.messages if m["role"] == "tool")
            reference = re.search(r"resource_ref: (fref1_[^\s]+)", output)[1]
            return ({0: tc("file_delete", {"resource_refs": [reference]}, "delete")}, "", 1, 1, 1)
        return ({}, "完成", 1, 1, 1)
    loop._stream_one_turn = AsyncMock(side_effect=model_turn)
    result = await loop.run([], e.tool_runtime.advertised(), [], ctx, ExecutionBudget(max_turns=5))
    assert result.is_llm_synthesis and result.text == "完成"
    assert not target.exists() and e._handlers["file_delete"].await_count == 1
    assert e.tool_confirmer.await_count == 1 and e._record_deleted_files.call_count == 1


async def test_budget_expires_during_confirmation_before_invocation(fixture):
    from services.agent.execution_budget import ExecutionBudget
    e, _, create = fixture
    target = create("report.csv")
    e.execution_budget = ExecutionBudget()
    async def approve(*_):
        e.execution_budget._start -= 601
        return True
    e.tool_confirmer.side_effect = approve
    lifecycle = SimpleNamespace(replay=AsyncMock(return_value=None), begin=AsyncMock(), complete=AsyncMock())
    result = await e.tool_runtime.execute("file_delete", {"files": ["report.csv"]}, lifecycle=lifecycle)
    assert not result.execution.handler_started and target.exists()
    lifecycle.begin.assert_not_awaited()
    e._handlers["file_delete"].assert_not_awaited()


@pytest.mark.parametrize("args", [{}, {"filename": ""}, {"filename": "  \t　"}])
async def test_restore_missing_selector_stops_before_lookup(fixture, args):
    from services.tools.runtime_context import check_deferred_resources

    e, _, _ = fixture
    e._find_deleted_record = AsyncMock(return_value=None)
    result = await e.tool_runtime.execute("restore_file", args)
    assert not result.execution.handler_started
    assert "RESOURCE_TARGET_REQUIRED" in str(result.exception)
    assert '{"filename":"销售报表.xlsx"}' in str(result.exception)
    with pytest.raises(FileTargetError, match="RESOURCE_TARGET_REQUIRED"):
        await check_deferred_resources(e, "restore_file", args)
    e._find_deleted_record.assert_not_awaited()
    e.tool_confirmer.assert_not_awaited()


async def test_restore_missing_record_and_conflicting_name_are_distinct(fixture):
    e, _, _ = fixture
    e._find_deleted_record = AsyncMock(return_value=None)
    result = await e.tool_runtime.execute("restore_file", {"filename": " missing.csv "})
    assert not result.execution.handler_started and "RESOURCE_NOT_FOUND" in str(result.exception)
    e._find_deleted_record.assert_awaited_once_with("missing.csv")
    e._find_deleted_record.return_value = {"id": 123, "relative_path": "org/o1/u1/uploads/other.csv"}
    result = await e.tool_runtime.execute("restore_file", {"filename": "missing.csv", "record_id": 123})
    assert not result.execution.handler_started and "RESOURCE_SELECTOR_CONFLICT" in str(result.exception)
    e._find_deleted_record.assert_awaited_with("missing.csv", record_id=123)


@pytest.fixture
def deleted_cursor(monkeypatch):
    from unittest.mock import MagicMock

    cur = AsyncMock()
    manager = MagicMock()
    manager.__aenter__.return_value = MagicMock()
    manager.__aenter__.return_value.cursor.return_value = cur
    cur.__aenter__.return_value = cur
    monkeypatch.setattr("services.knowledge_config.is_kb_available", lambda: True)
    monkeypatch.setattr("services.knowledge_config.get_pg_connection", AsyncMock(return_value=manager))
    return cur


async def test_deleted_record_ambiguity_uses_real_lookup(fixture, deleted_cursor):
    e, _, _ = fixture
    cur = deleted_cursor
    cur.fetchmany.return_value = [(1, "org/o1/u1/a.csv", "backup1"), (2, "org/o1/u1/a.csv", "backup2")]
    result = await e.tool_runtime.execute("restore_file", {"filename": "a.csv"})
    assert not result.execution.handler_started and "RESOURCE_AMBIGUOUS" in str(result.exception)
    assert "record_id=1" in str(result.exception) and "record_id=2" in str(result.exception)
    cur.fetchmany.return_value = [cur.fetchmany.return_value[1]]
    assert (await e._find_deleted_record("", record_id=2))["id"] == 2
    assert cur.execute.call_args.args[1]["record_id"] == 2


async def test_restore_candidates_only_disclose_guarded_records(fixture, deleted_cursor):
    from services.tools.file_calls import active_file_call, resolve_file_call
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    from services.tools.runtime_context import check_deferred_resources

    e, _, _ = fixture
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("restore",), directories=("A",)),), "test", True)
    visible = (11, "org/o1/u1/A/换\n行/x.csv", "private1")
    hidden = (22, "org/o1/u1/B/hidden\nraw/x.csv", "private2")
    outside = (33, "org/o1/u2/A/x.csv", "private3")
    cur = deleted_cursor
    cur.fetchmany.return_value = [hidden, outside, visible]
    args = {"filename": "x.csv"}
    assert await e._find_deleted_record("x.csv") is None
    outer = resolve_file_call(e, "restore_file", args)
    with outer.activate():
        with pytest.raises(FileTargetError) as caught:
            await check_deferred_resources(e, "restore_file", args)
        assert active_file_call("restore_file") is outer
    result = await e.tool_runtime.execute("restore_file", args)
    assert not result.execution.handler_started
    assert active_file_call("restore_file") is None
    assert str(caught.value) == result.error.message
    assert result.error.message == "RESOURCE_AMBIGUOUS: 请指定 record_id\n- 'A/换\\n行/x.csv' (record_id=11)"
    cur.fetchmany.return_value = [outside, hidden]
    unavailable = await e.tool_runtime.execute("restore_file", args)
    cur.fetchmany.return_value = []
    missing = await e.tool_runtime.execute("restore_file", args)
    assert unavailable.error.message == missing.error.message
    assert not unavailable.execution.handler_started
    for row in (hidden, outside):
        cur.fetchmany.return_value = [row]
        result = await e.tool_runtime.execute("restore_file", {"record_id": row[0], "filename": "other.csv"})
        assert not result.execution.handler_started
        assert result.error.kind == "RESOURCE_NOT_FOUND"
        assert "hidden" not in result.error.message and "org/" not in result.error.message
        assert active_file_call("restore_file") is None
    e.tool_confirmer.assert_not_awaited()


async def test_restore_bare_name_does_not_reveal_hidden_record_count(fixture, monkeypatch, deleted_cursor):
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule

    e, _, _ = fixture
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("restore",), directories=("A",)),), "test", True)
    oss = Mock()
    monkeypatch.setattr("services.oss_service.get_oss_service", oss)
    hidden = (22, "org/o1/u1/B/x.csv", "private")
    receipts = []
    for rows in ([], [hidden], [hidden, (33, "org/o1/u1/C/x.csv", "other")]):
        deleted_cursor.fetchmany.return_value = rows
        result = await e.tool_runtime.execute("restore_file", {"filename": " x.csv "})
        assert not result.execution.handler_started
        assert result.error.kind == "RESOURCE_NOT_FOUND"
        receipts.append((result.error, result.model_content("chat"), result.model_content("tool_loop")))
    assert receipts[0] == receipts[1] == receipts[2]
    deleted_cursor.fetchmany.return_value = [hidden]
    for args in ({"record_id": 22}, {"filename": "B/x.csv"}, {"record_id": 22, "filename": "x.csv"}):
        result = await e.tool_runtime.execute("restore_file", args)
        assert not result.execution.handler_started and result.error.kind == "RESOURCE_NOT_FOUND"
    oss.assert_not_called()
    e.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("expires_after", [1, 2])
async def test_restore_candidates_expiry_discard_all(fixture, monkeypatch, deleted_cursor, expires_after):
    from services.tools import resource_access
    from services.tools.file_calls import active_file_call

    e, _, _ = fixture
    clock = SimpleNamespace(time=Mock(return_value=1))
    monkeypatch.setattr(resource_access, "time", clock)
    e.resource_access_boundary = resource_access.ResourceAccessBoundary(
        (resource_access.ResourceRule(("restore",), directories=("A",)),), "test", True, expires_at=2)
    cur = deleted_cursor
    cur.fetchmany.return_value = [(11, "org/o1/u1/A/x.csv", "key1"), (22, "org/o1/u1/A/x.csv", "key2")]
    guarded = FileTargetResolver.guarded
    checked = []

    def expire(resolver, value):
        path = guarded(resolver, value)
        checked.append(path)
        if len(checked) == expires_after:
            clock.time.return_value = 2
        return path

    monkeypatch.setattr(FileTargetResolver, "guarded", expire)
    result = await e.tool_runtime.execute("restore_file", {"filename": "x.csv"})
    assert len(checked) == expires_after and not result.execution.handler_started
    assert result.error.kind == "RESOURCE_AUTHORIZATION_EXPIRED"
    assert "record_id" not in result.error.message and "x.csv" not in result.error.message
    assert active_file_call("restore_file") is None
    e.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("change", ["boundary", "manifest", "user_id", "workspace_user_id", "org_id"])
async def test_restore_lookup_cannot_use_stale_grants(fixture, monkeypatch, deleted_cursor, count, change):
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
    from services.tools.resource_access import ResourceAccessBoundary, ResourceAccessError, ResourceRule
    from services.tools.runtime_context import check_deferred_resources

    e, _, _ = fixture
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("restore",), directories=("A",)),), "test", True)
    asset = ResourceAsset("asset", "x.csv", "A/x.csv", "text/csv", 3, "")
    e.resource_manifest = ResourceManifest("t", "m", (asset,), "test")

    async def revoke(size):
        if change == "boundary":
            e.resource_access_boundary = ResourceAccessBoundary(
                (ResourceRule(("restore",), directories=("B",)),), "test", True)
        elif change == "manifest":
            e.resource_manifest = ResourceManifest("t", "m", (), "test")
        else:
            setattr(e, change, "changed")
        return [(n, "org/o1/u1/A/x.csv", "private") for n in range(1, count + 1)]

    deleted_cursor.fetchmany.side_effect = revoke
    args = {"filename": "x.csv"}
    oss = Mock()
    monkeypatch.setattr("services.oss_service.get_oss_service", oss)
    if change == "manifest":
        args["scope"] = "current"
        with pytest.raises(ResourceAccessError, match="RESOURCE_ACTION_DENIED") as denied:
            await check_deferred_resources(e, "restore_file", args)
        message = str(denied.value)
    else:
        result = await e.tool_runtime.execute("restore_file", args)
        assert not result.execution.handler_started and result.error.kind == "RESOURCE_ACTION_DENIED"
        message = result.error.message
    assert "A/x.csv" not in message and "record_id" not in message
    oss.assert_not_called()
    e.tool_confirmer.assert_not_awaited()


async def test_cache_file_lock_wait_is_cancellable(tmp_path):
    from services.agent.data_query_cache import _FileLock
    path = str(tmp_path / "cache.lock")
    entered = asyncio.Event()
    async def waiter():
        entered.set()
        async with _FileLock(path):
            pytest.fail("lock entered before owner released")
    async with _FileLock(path):
        task = asyncio.create_task(waiter())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with _FileLock(path):
        pass  # cancelled waiter did not retain ownership


async def test_cold_actor_resumes_signed_target_without_second_dialog(fixture, monkeypatch):
    from dataclasses import asdict, replace
    from services.tools.file_calls import resolve_file_call
    from services.tools.policy import _digest
    from services.tools.runtime_context import refresh_context
    from services import tool_confirmation_receipts as receipts
    from services.websocket_manager import WebSocketManager
    from tests.test_tool_production_integration import InvocationStore, actor_harness
    e, _, create = fixture
    target = create("uploads/report.csv")
    e.task_id, e.conversation_id = "task1", "c1"
    args = {"resource_refs": [FileTargetResolver(e).reference(target)]}
    runtime = e.tool_runtime
    context = await refresh_context(e, runtime.context("call"), runtime.registry)
    prepared = resolve_file_call(e, "file_delete", args)
    await prepared.prepare()
    decision = runtime.policy.decide("file_delete", replace(context, resource_versions=prepared.binding), prepared.arguments)
    digest = _digest(asdict(decision.confirmation_binding))
    # A fresh runtime has no pending task or receipt from the first process.
    e._tool_runtime = None
    store = InvocationStore()
    harness = actor_harness(store)
    ticket = dict(tool_call_id="approval2:signed-target", expires_at="2099-01-01T00:00:00+00:00")
    issue, consume, close = Mock(return_value=ticket), Mock(return_value=True), Mock()
    monkeypatch.setattr(receipts, "issue_confirmation", issue)
    monkeypatch.setattr(receipts, "consume_confirmation", consume)
    monkeypatch.setattr(receipts, "close_confirmation", close)
    manager = WebSocketManager()
    manager.send_to_task_or_user = AsyncMock()
    monkeypatch.setattr("services.handlers.chat_tool_mixin.ws_manager", manager)
    e.tool_confirmer = lambda call, ctx, decision: harness._confirm_tool_call(call, ctx, decision, "m1")
    await invoke("chat", e, [tc("file_delete", args)], monkeypatch, harness)
    owner = dict(user_id="u1", org_id="o1", conversation_id="c1", task_id="task1", execution_token="lease")
    issue.assert_called_once_with(**owner, binding_digest=digest, timeout=60.0, mcp=None)
    consume.assert_called_once_with(**owner, tool_call_id=ticket["tool_call_id"], binding_digest=digest)
    close.assert_called_once_with(**owner, tool_call_id=ticket["tool_call_id"])
    assert not manager._pending_confirms
    assert not target.exists() and e._handlers["file_delete"].await_count == 1
    completed, = store.completed
    assert (completed["task_id"], completed["turn_id"], completed["tool_call_id"],
            completed["execution_token"], completed["status"]) == ("task1", "turn", "call", "lease", "succeeded")
    assert not [c for c in manager.send_to_task_or_user.call_args_list if c.args[-1]["type"] == "tool_confirm_request"]


async def test_source_snapshot_rejects_change_and_cleans_temporary_files(tmp_path):
    from services.file_resources import source_snapshot
    source = tmp_path / "report.csv"
    source.write_text("old")
    staging = tmp_path / "staging"
    with pytest.raises(FileTargetError, match="RESOURCE_CHANGED"):
        async with source_snapshot(str(source), str(staging)) as snapshot:
            source.write_text("new")
            assert Path(snapshot).read_text() == "old"
    assert not list(staging.iterdir())


async def test_cancelled_oss_sync_drains_source_read_before_unlock(fixture):
    import threading
    import fcntl
    import os
    from services.oss_service import OSSService
    from services.workspace_coordination import _open
    _, files, create = fixture
    target = create("report.csv")
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    def put(*_, **__):
        loop.call_soon_threadsafe(started.set)
        release.wait(5)
        assert target.read_text() == "x\n1\n"
    oss = object.__new__(OSSService)
    oss.bucket = SimpleNamespace(put_object_from_file=put)
    oss.get_url = Mock(return_value="https://test.invalid/resource")
    async def upload():
        async with workspace_lock(files.workspace_root, write=True):
            await oss.sync_workspace_file(target, "report.csv")
    task = asyncio.create_task(upload())
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        fd = _open(files.workspace_root)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("failure", ["unreadable", "limit"])
async def test_incomplete_candidate_inventory_never_selects_first(fixture, monkeypatch, failure):
    e, files, create = fixture
    target = create("report.csv")
    def walk(root, *, onerror, **_):
        if failure == "limit":
            yield str(root), [], ["report.csv"] * 20001
        else:
            yield str(root), [], ["report.csv"]
            onerror(PermissionError("unreadable subdirectory"))
    monkeypatch.setattr("services.file_resources.os.walk", walk)
    result = await e.tool_runtime.execute("file_delete", {"files": ["report"]})
    assert not result.execution.handler_started and "RESOURCE_SEARCH_INCOMPLETE" in str(result.exception)
    assert target.exists()
    e.tool_confirmer.assert_not_awaited()
    e._handlers["file_delete"].assert_not_awaited()


async def test_colliding_legacy_fid_and_tampered_reference_are_not_authority(fixture, monkeypatch):
    e, _, create = fixture
    first = create("a.csv")
    second = create("b.csv")
    monkeypatch.setattr("services.agent.file_id.compute_fid", lambda *_: "fid_abcd1234")
    collision = await e.tool_runtime.execute("file_delete", {"file_ids": ["fid_abcd1234"]})
    reference = FileTargetResolver(e).reference(first).replace("fref1_", "fref1_a", 1)
    forged = await e.tool_runtime.execute("file_delete", {"resource_refs": [reference]})
    assert not collision.execution.handler_started and "RESOURCE_AMBIGUOUS" in str(collision.exception)
    assert not forged.execution.handler_started and "RESOURCE_REFERENCE_INVALID" in str(forged.exception)
    assert first.exists() and second.exists()
    e.tool_confirmer.assert_not_awaited()
    e._handlers["file_delete"].assert_not_awaited()


async def test_cancel_between_batch_deletes_stops_remaining_and_records_completed(fixture, monkeypatch):
    import os
    e, _, create = fixture
    first, second = create("a.csv"), create("b.csv")
    event = asyncio.Event()
    e.cancellation_event = event
    remove = os.remove
    def delete_then_cancel(path):
        remove(path)
        event.set()
    monkeypatch.setattr("services.agent.file_delete_mixin.os.remove", delete_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await e.execute("file_delete", {"files": ["a.csv", "b.csv"]})
    assert not first.exists() and second.exists()
    assert e._handlers["file_delete"].await_count == 1
    e._record_deleted_files.assert_called_once_with([{"raw": str(first), "resolved": str(first)}])


async def test_csv_and_tsv_same_bytes_have_distinct_conversion_identity(tmp_path):
    import pandas as pd
    from services.agent.data_query_cache import ensure_parquet_cache_csv
    csv, tsv = tmp_path / "table.csv", tmp_path / "table.tsv"
    csv.write_text("a\tb\n1\t2\n")
    tsv.write_bytes(csv.read_bytes())
    staging = tmp_path / "staging"
    staging.mkdir()
    comma, _ = await ensure_parquet_cache_csv(str(csv), str(staging))
    tab, _ = await ensure_parquet_cache_csv(str(tsv), str(staging))
    assert comma != tab
    assert len(pd.read_parquet(comma).columns) == 1
    assert len(pd.read_parquet(tab).columns) == 2


async def test_shared_content_cache_does_not_rebind_its_metadata_to_each_caller(fixture):
    from services.agent.file_path_cache import get_file_cache
    e, _, create = fixture
    first, second = create("a/report.csv"), create("b/another.csv")
    result_a = await e.execute("file_analyze", {"path": str(first), "scope": "workspace"})
    path = get_file_cache(e.conversation_id).resolve(str(first))
    metadata = Path(path.replace(".parquet", ".meta.json"))
    before = metadata.read_bytes()
    result_b = await e.execute("file_analyze", {"path": str(second), "scope": "workspace"})
    assert get_file_cache(e.conversation_id).resolve(str(second)) == path
    assert metadata.read_bytes() == before
    assert "a/report.csv" in result_a.summary and "b/another.csv" in result_b.summary


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    from core.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path))
    monkeypatch.setattr(settings, "file_workspace_enabled", True)
    files = FileExecutor(str(tmp_path), "u1", "o1")
    root = Path(files.workspace_root)
    e = ToolExecutor(IdentityDB(), "u1", str(uuid4()), "o1", tool_confirmer=AsyncMock(return_value=True))
    e._record_deleted_files = Mock()
    e._handlers["file_delete"] = AsyncMock(wraps=e._handlers["file_delete"])
    def create(path, content="x\n1\n"):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target
    return e, files, create


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("selector", ["name", "partial", "path", "fid", "reference"])
async def test_search_then_delete_real_handlers(fixture, monkeypatch, entry, selector):
    e, files, create = fixture
    target = create("uploads/report | final.csv")
    result = await e.execute("file_search", {"keyword": "report |", "scope": "workspace"})
    assert "uploads/report | final.csv" in result.summary
    ref = re.search(r"resource_ref: (\S+)", result.summary)[1]
    fid = re.search(r"\[(fid_\w+)\]", result.summary)[1]
    args = {"name": {"files": [target.name]}, "partial": {"files": ["report | final"]},
            "path": {"files": ["uploads/report | final.csv"]}, "fid": {"file_ids": [fid]},
            "reference": {"resource_refs": [ref]}}[selector]
    await invoke(entry, e, [tc("file_delete", args)], monkeypatch)
    assert not target.exists()
    assert e._handlers["file_delete"].await_count == 1
    assert e.tool_confirmer.await_count == 1
    assert e._record_deleted_files.call_count == 1


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("case", ["missing", "ambiguous", "plan", "denied", "changed", "foreign"])
async def test_bad_target_never_reaches_handler(fixture, monkeypatch, entry, case):
    e, files, create = fixture
    target = create("uploads/report.csv")
    args = {"files": ["report.csv"]}
    if case == "missing": args = {"files": ["missing.csv"]}
    if case == "ambiguous": create("other/report.csv")
    if case == "plan": e.permission_mode = "plan"
    if case == "denied": e.tool_confirmer.return_value = False
    if case == "foreign": args = {"files": [str(Path(files.workspace_root).parent / "other/private.csv")]}
    if case == "changed":
        async def approve(*_):
            target.write_text("replacement")
            return True
        e.tool_confirmer.side_effect = approve
    await invoke(entry, e, [tc("file_delete", args)], monkeypatch)
    assert target.exists()
    assert e._handlers["file_delete"].await_count == 0
    assert e._record_deleted_files.call_count == 0
    if case not in {"denied", "changed"}:
        assert e.tool_confirmer.await_count == 0


async def test_cold_reference_and_fid_are_scoped_and_resolvable(fixture):
    from services.agent.file_id import compute_fid
    e, files, create = fixture
    target = create("uploads/report.csv")
    reference = FileTargetResolver(e).reference(target)
    e.conversation_id = str(uuid4())
    resolver = FileTargetResolver(e)
    assert resolver.resolve(reference).path == target
    assert resolver.resolve(compute_fid("o1", "uploads/report.csv")).path == target
    e.workspace_user_id = "other"
    with pytest.raises(PermissionError):
        FileTargetResolver(e).resolve(reference)


async def test_explicit_path_does_not_use_same_named_cache(fixture):
    from services.agent.file_path_cache import get_file_cache
    e, files, create = fixture
    target = create("uploads/report.csv")
    get_file_cache(e.conversation_id).register("uploads/report.csv", workspace=str(target))
    result = await e.tool_runtime.execute("file_analyze", {"path": "other/report.csv", "scope": "workspace"})
    assert not result.execution.handler_started
    assert target.exists()


async def test_missing_manifest_item_has_no_actionable_reference(fixture):
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
    e, _, _ = fixture
    e.resource_manifest = ResourceManifest("t", "m", (
        ResourceAsset("a", "ghost.csv", "ghost.csv", "text/csv", 3, ""),), "test")
    result = await e.execute("file_search", {"scope": "current"})
    assert "不可用" in result.summary
    assert "fref1_" not in result.summary and "fid_" not in result.summary


@pytest.mark.parametrize("selector", [
    {"filename": "restored.csv"}, {"record_id": 123},
    {"filename": "  ", "record_id": 123}, {"filename": "restored.csv", "record_id": 123},
])
async def test_restore_no_clobber_and_pinned_record(fixture, monkeypatch, selector):
    e, files, create = fixture
    target = create("uploads/restored.csv", "current")
    record = {"id": 123, "relative_path": "org/o1/u1/uploads/restored.csv", "oss_object_key": "mock"}
    e._find_deleted_record = AsyncMock(return_value=record)
    e._mark_restored = AsyncMock()
    download = Mock(side_effect=lambda key, path, **kwargs: Path(path).write_text("backup"))
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=SimpleNamespace(
        get_object_to_file=download, get_object_meta=Mock(return_value=SimpleNamespace(etag="backup-version")))))
    result = await e.tool_runtime.execute("restore_file", selector)
    assert not result.execution.handler_started and target.read_text() == "current"
    download.assert_not_called()
    target.unlink()
    result = await e.tool_runtime.execute("restore_file", selector)
    assert result.execution.handler_started and target.read_text() == "backup"
    assert result.raw.summary == "已恢复到 'uploads/restored.csv'"
    download.assert_called_once()
    assert download.call_args.kwargs == {"headers": {"If-Match": '"backup-version"'}}
    e._mark_restored.assert_awaited_once_with(123)
    assert e._find_deleted_record.call_args.kwargs == {"record_id": 123}


@pytest.mark.parametrize("native", [False, True])
async def test_restore_receipt_uses_guarded_target(fixture, monkeypatch, native):
    from services.task_execution import file_restores

    e, files, _ = fixture
    target = Path(files.workspace_root) / "换\n行" / "报表.csv"
    record = {"id": 123, "relative_path": "org/o1/u1/换\n行/报表.csv", "oss_object_key": "private-key"}
    e._find_deleted_record = AsyncMock(return_value=record)
    e._mark_restored = AsyncMock()
    bucket = Mock()
    bucket.get_object_meta.return_value.etag = "v1"
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    if native:
        session = SimpleNamespace(intent=record, dispatch=AsyncMock(), complete=AsyncMock(),
                                  bound={"operation_id": "a" * 64, "native_id": str(uuid4())})
        monkeypatch.setattr(file_restores, "prepare", AsyncMock(return_value=session))
        bucket.get_object_to_file.side_effect = lambda key, path, **kwargs: Path(path).write_text("backup")
    else:
        bucket.get_object_to_file.side_effect = OSError(f"private-key {target}")
    result = await e.execute("restore_file", {"record_id": 123})
    assert "换\\n行/报表.csv" in result.summary
    assert "private-key" not in result.summary and "org/o1/u1" not in result.summary
    if native:
        assert result.status == "success" and target.read_text() == "backup"
        session.complete.assert_awaited_once()
    else:
        assert result.status == "error" and result.error_message == result.summary
        assert not target.exists()
        e._mark_restored.assert_not_awaited()


async def test_csv_tail_change_rebuilds_real_conversion(fixture, tmp_path):
    import pandas as pd
    from services.agent.data_query_cache import ensure_parquet_cache_csv
    e, _, create = fixture
    prefix = "value\n" + "1\n" * 524288
    source = create("uploads/large.csv", prefix + "2\n")
    staging = tmp_path / "staging"
    staging.mkdir()
    first, _ = await ensure_parquet_cache_csv(str(source), str(staging))
    source.write_text(prefix + "9\n")
    second, _ = await ensure_parquet_cache_csv(str(source), str(staging))
    assert first != second
    assert pd.read_parquet(second).iloc[-1, 0] == 9


async def test_cross_conversation_writer_waits_for_readers(fixture):
    _, files, _ = fixture
    root = files.workspace_root
    a, b, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    trace = []
    async def reader(name, event):
        async with workspace_lock(root):
            trace.append(name + "+")
            event.set()
            await release.wait()
            trace.append(name + "-")
    async def writer():
        async with workspace_lock(root, write=True):
            trace.append("C+")
            assert "A-" in trace and "B-" in trace
            trace.append("C-")
    readers = [asyncio.create_task(reader("A", a)), asyncio.create_task(reader("B", b))]
    await asyncio.wait_for(asyncio.gather(a.wait(), b.wait()), 2)
    c = asyncio.create_task(writer())
    release.set()
    await asyncio.wait_for(asyncio.gather(*readers, c), 2)
    assert trace.index("A+") < trace.index("B-") and trace.index("B+") < trace.index("A-")


async def test_cancellation_waiting_for_workspace_never_registers_invocation(fixture):
    e, files, create = fixture
    create("uploads/report.csv")
    started, release = asyncio.Event(), asyncio.Event()
    checked = asyncio.Event()
    async def replay(*_):
        checked.set()
        return None
    lifecycle = SimpleNamespace(replay=replay, begin=AsyncMock(), complete=AsyncMock())
    async def blocker():
        async with workspace_lock(files.workspace_root, write=True):
            started.set()
            await release.wait()
    holding = asyncio.create_task(blocker())
    await started.wait()
    task = asyncio.create_task(e.tool_runtime.execute("file_delete", {"files": ["uploads/report.csv"]}, lifecycle=lifecycle))
    await asyncio.wait_for(checked.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await holding
    lifecycle.begin.assert_not_called()
    e._handlers["file_delete"].assert_not_called()


async def test_complete_filename_does_not_select_another_extension(fixture):
    from services.agent.file_path_cache import get_file_cache
    e, _, create = fixture
    target = create("uploads/report.xlsx")
    get_file_cache(e.conversation_id).register("uploads/report.xlsx", workspace=str(target))
    result = await e.tool_runtime.execute("file_delete", {"files": ["report.csv"]})
    assert not result.execution.handler_started and target.exists()
    e.tool_confirmer.assert_not_called()


async def test_analysis_uses_real_conversion_and_invalidates_source_cache(fixture):
    import pandas as pd
    from services.agent.file_path_cache import get_file_cache
    e, _, create = fixture
    source = create("uploads/report.csv", "value\n2\n")
    result = await e.execute("file_analyze", {"path": "uploads/report.csv", "scope": "workspace"})
    assert result.status == "success"
    cache = get_file_cache(e.conversation_id)
    first = cache.resolve(str(source))
    assert pd.read_parquet(first).iloc[0, 0] == 2
    source.write_text("value\n9\n")
    assert cache.resolve(str(source)) is None
    result = await e.execute("file_analyze", {"path": "uploads/report.csv", "scope": "workspace"})
    assert result.status == "success"
    second = cache.resolve(str(source))
    assert first != second and pd.read_parquet(second).iloc[0, 0] == 9


async def test_changed_backup_and_denied_invocation_never_enter_handler(fixture, monkeypatch):
    e, _, _ = fixture
    record = {"id": 1, "relative_path": "org/o1/u1/backup.csv", "oss_object_key": "mock"}
    e._find_deleted_record = AsyncMock(return_value=record)
    e._handlers["restore_file"] = AsyncMock(wraps=e._handlers["restore_file"])
    head = Mock(side_effect=[SimpleNamespace(etag="first"), SimpleNamespace(etag="second")])
    download = Mock()
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=SimpleNamespace(
        get_object_meta=head, get_object_to_file=download)))
    lifecycle = SimpleNamespace(replay=AsyncMock(return_value=None), begin=AsyncMock(), complete=AsyncMock())
    result = await e.tool_runtime.execute("restore_file", {"filename": "backup.csv"}, lifecycle=lifecycle)
    assert not result.execution.handler_started and "RESOURCE_CHANGED" in str(result.exception)
    lifecycle.begin.assert_not_called()
    download.assert_not_called()
    e._handlers["restore_file"].assert_not_called()


async def test_invocation_refusal_is_before_real_delete(fixture):
    e, _, create = fixture
    target = create("uploads/report.csv")
    lifecycle = SimpleNamespace(replay=AsyncMock(return_value=None),
        begin=AsyncMock(side_effect=PermissionError("invocation refused")), complete=AsyncMock())
    result = await e.tool_runtime.execute("file_delete", {"files": ["uploads/report.csv"]}, lifecycle=lifecycle)
    assert not result.execution.handler_started and target.exists()
    lifecycle.begin.assert_awaited_once()
    lifecycle.complete.assert_not_called()
    e._handlers["file_delete"].assert_not_called()


async def test_group_actor_deletes_owner_resource_only(fixture, monkeypatch):
    e, files, create = fixture
    from core.config import get_settings
    personal = create("report.csv")
    group_files = FileExecutor(get_settings().file_workspace_root, "channel-owner", "o1")
    group = Path(group_files.workspace_root) / "report.csv"
    group.write_text("group")
    db = IdentityDB(scope_type="channel", source="wecom", scope_id="channel1")
    db.conversation["user_id"] = None
    scope = SimpleNamespace(actor_user_id="u1", workspace_owner_id="channel-owner")
    owner = ToolExecutor(db, "u1", str(uuid4()), "o1", workspace_user_id="channel-owner",
        context_scope="channel", personal_context_allowed=False, execution_scope=scope,
        channel_scope_id="channel1", tool_confirmer=AsyncMock(return_value=True))
    owner._record_deleted_files = Mock()
    ref = FileTargetResolver(owner).reference(group)
    result = await owner.execute("file_delete", {"resource_refs": [ref]})
    assert result.status == "success" and not group.exists() and personal.exists()
    with pytest.raises(PermissionError):
        FileTargetResolver(e).resolve(ref)


@pytest.mark.parametrize("operation", ["pause", "resume", "delete", "update"])
async def test_ambiguous_scheduled_id_does_not_submit_proposal(operation):
    from services.scheduler.chat_task_manager import ChatTaskManager
    rows = [{"id": "12345678-aaaa", "name": "A"}, {"id": "12345678-bbbb", "name": "B"}]
    db = Mock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = rows
    manager = ChatTaskManager(db, "u1", "o1")
    manager._propose_chat_change = AsyncMock()
    result = await getattr(manager, "_handle_" + operation)({"task_id": "12345678"})
    assert all(row["id"] in result["text"] for row in rows)
    manager._propose_chat_change.assert_not_called()


async def test_cross_process_shared_and_exclusive_lock_protocol(fixture):
    import sys
    _, files, _ = fixture
    code = '''
import fcntl, sys
from services.workspace_coordination import _open
fd = _open(sys.argv[1])
fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
print('shared', flush=True)
fcntl.flock(fd, fcntl.LOCK_UN)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    raise AssertionError('writer entered while reader held lock')
except BlockingIOError:
    print('blocked', flush=True)
sys.stdin.readline()
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print('exclusive', flush=True)
'''
    async with workspace_lock(files.workspace_root):
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", code, files.workspace_root,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        assert await asyncio.wait_for(child.stdout.readline(), 3) == b"shared\n"
        assert await asyncio.wait_for(child.stdout.readline(), 3) == b"blocked\n"
    child.stdin.write(b"continue\n")
    await child.stdin.drain()
    stdout, stderr = await asyncio.wait_for(child.communicate(), 3)
    assert child.returncode == 0, stderr.decode()
    assert stdout == b"exclusive\n"


@pytest.mark.parametrize("visible", [1, 30, 31])
async def test_restore_only_caps_authorized_candidates(fixture, deleted_cursor, visible):
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule

    e, _, _ = fixture
    e.tool_entrypoint = "model"
    e.resource_access_boundary = ResourceAccessBoundary((
        ResourceRule(("restore",), directories=("A",)), ResourceRule(("read",), directories=(".",)),
    ), "test", True)
    rows = [(n, "org/o1/u1/B/x.csv", "hidden") for n in range(300, 172, -1)]
    rows += [(n, "org/o1/u1/A/x.csv", "allowed") for n in range(100, 100 - visible, -1)]
    deleted_cursor.fetchmany.side_effect = [rows[:64], rows[64:128], rows[128:]]
    result = await e.tool_runtime.execute("restore_file", {"filename": "x.csv"})
    assert not result.execution.handler_started and result.error.kind == "RESOURCE_AMBIGUOUS"
    assert result.error.message.count("record_id=") == min(visible, 30)
    assert "record_id=100" in result.error.message and "B/" not in result.error.message
    assert ("还有更多" in result.error.message) == (visible == 31)
    assert deleted_cursor.fetchmany.await_count == 3
    assert "ORDER BY id DESC" in deleted_cursor.execute.call_args.args[0]


@pytest.mark.parametrize("stage", ["compat_download", "native_download", "native_dispatch"])
@pytest.mark.parametrize("change", ["ok", "swapped", "expired"])
async def test_restore_publication_checks_original_grants(fixture, monkeypatch, stage, change):
    from services.task_execution import file_restores
    from services.tools import resource_access

    e, files, _ = fixture
    e.tool_entrypoint = "model"
    clock = SimpleNamespace(time=Mock(return_value=1))
    monkeypatch.setattr(resource_access, "time", clock)
    e.resource_access_boundary = resource_access.ResourceAccessBoundary(
        (resource_access.ResourceRule(("restore",), directories=("A",)),), "test", True, expires_at=2)
    record = {"id": 111, "relative_path": "org/o1/u1/A/x.csv", "oss_object_key": "key"}
    e._find_deleted_record = AsyncMock(return_value=record)
    e._mark_restored = AsyncMock()
    target = Path(files.workspace_root) / "A/x.csv"

    def change_access():
        assert not target.exists()
        if change == "swapped":
            e.resource_access_boundary = resource_access.ResourceAccessBoundary(
                (resource_access.ResourceRule(("restore",), directories=("B",)),), "test", True)
        elif change == "expired":
            clock.time.return_value = 2

    def download(key, path, **kwargs):
        Path(path).write_text("backup")
        if stage.endswith("download"):
            change_access()

    bucket = Mock()
    bucket.get_object_to_file.side_effect = download
    bucket.get_object_meta.return_value.etag = "v1"
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    session = SimpleNamespace(intent=record, dispatch=AsyncMock(side_effect=lambda _: change_access()
                              if stage == "native_dispatch" else None), complete=AsyncMock(),
                              bound={"operation_id": "a" * 64, "native_id": str(uuid4())})
    if stage.startswith("native"):
        monkeypatch.setattr(file_restores, "prepare", AsyncMock(return_value=session))
    result = await e.tool_runtime.execute("restore_file", {"record_id": 111})
    assert e._find_deleted_record.await_count >= 2
    assert e._find_deleted_record.call_args.kwargs == {"record_id": 111}
    bucket.get_object_to_file.assert_called_once()
    if change == "ok":
        assert result.status == "success" and target.read_text() == "backup"
        return
    assert result.is_failure and not target.exists()
    session.complete.assert_not_awaited()
    e._mark_restored.assert_not_awaited()
    snapshot = file_restores.snapshot_path(files, session.bound["operation_id"], session.bound["native_id"])
    if stage == "native_dispatch":
        assert result.outcome == "uncertain" and snapshot.read_text() == "backup"
    else:
        session.dispatch.assert_not_awaited()
        assert not snapshot.exists()


@pytest.mark.parametrize("signal", ["lost", "pause", "budget", "cancel"])
async def test_restore_dispatch_interruption_keeps_evidence(fixture, monkeypatch, signal):
    from services.conversation_state import ConversationPauseRequested
    from services.task_execution import file_restores
    from services.tools.feedback import BudgetExhausted

    e, files, _ = fixture
    record = {"id": 111, "relative_path": "org/o1/u1/A/x.csv", "oss_object_key": "key"}
    e._find_deleted_record = AsyncMock(return_value=record)
    e._mark_restored = AsyncMock()
    bucket = Mock()
    bucket.get_object_to_file.side_effect = lambda key, path, **kwargs: Path(path).write_text("backup")
    bucket.get_object_meta.return_value.etag = "v1"
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    failure = {"lost": OSError, "budget": BudgetExhausted, "pause": ConversationPauseRequested,
               "cancel": asyncio.CancelledError}[signal]
    session = SimpleNamespace(intent=record, dispatch=AsyncMock(side_effect=failure("interrupted")),
                              complete=AsyncMock(), bound={"operation_id": "a" * 64, "native_id": str(uuid4())})
    monkeypatch.setattr(file_restores, "prepare", AsyncMock(return_value=session))
    call = e.tool_runtime.execute("restore_file", {"record_id": 111})
    if signal in {"cancel", "pause"}:
        with pytest.raises(failure):
            await call
    else:
        result = await call
        if signal == "lost":
            assert result.outcome == "uncertain" and not result.error.safe_to_retry
        else:
            assert isinstance(result.exception, failure)
    snapshot = file_restores.snapshot_path(files, session.bound["operation_id"], session.bound["native_id"])
    assert snapshot.read_text() == "backup" and not (Path(files.workspace_root) / "A/x.csv").exists()
    session.dispatch.assert_awaited_once()
    session.complete.assert_not_awaited()
    e._mark_restored.assert_not_awaited()


async def test_restore_stops_before_query_when_actor_changes_during_connection(fixture, monkeypatch, deleted_cursor):
    from services import knowledge_config

    e, _, _ = fixture
    connect = knowledge_config.get_pg_connection

    async def change_actor():
        e.user_id = "replacement"
        return await connect()

    monkeypatch.setattr(knowledge_config, "get_pg_connection", change_actor)
    result = await e.tool_runtime.execute("restore_file", {"record_id": 11})
    assert result.error.kind == "RESOURCE_ACTION_DENIED" and not result.execution.handler_started
    deleted_cursor.execute.assert_not_awaited()


async def test_restore_interrupted_cursor_never_reports_a_miss_or_partial_selection(fixture, deleted_cursor):
    e, _, _ = fixture
    e.tool_entrypoint = "model"
    deleted_cursor.fetchmany.side_effect = OSError("internal SQL failure")
    result = await e.tool_runtime.execute("restore_file", {"filename": "a.csv"})
    assert result.error.kind == "RESOURCE_LOOKUP_FAILED" and not result.execution.handler_started
    assert "internal SQL failure" not in result.error.message
    deleted_cursor.__aexit__.assert_awaited_once()


async def test_restore_current_without_manifest_stops_before_query(fixture, deleted_cursor):
    from services.tools.runtime_context import check_deferred_resources
    from services.tools.resource_access import ResourceAccessError

    e, _, _ = fixture
    with pytest.raises(ResourceAccessError, match="RESOURCE_ACTION_DENIED"):
        await check_deferred_resources(e, "restore_file", {"scope": "current", "record_id": 22})
    deleted_cursor.execute.assert_not_awaited()


async def test_repeated_cancellation_drains_io_before_unlock(fixture):
    import fcntl
    import os
    import threading
    from services.workspace_coordination import finish_file_io, _open
    _, files, _ = fixture
    running, release = threading.Event(), threading.Event()
    trace = []
    def write():
        running.set()
        release.wait(3)
        trace.append("io_finished")
    async def operation():
        async with workspace_lock(files.workspace_root, write=True):
            await finish_file_io(write)
    task = asyncio.create_task(operation())
    assert await asyncio.to_thread(running.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    fd = _open(files.workspace_root)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with workspace_lock(files.workspace_root, write=True):
        assert trace == ["io_finished"]


@pytest.mark.parametrize("mode", ["compat", "native", "resume"])
async def test_delete_receipt_distinguishes_guarded_paths(fixture, monkeypatch, mode):
    from services.file_resources import content_digest, file_version
    from services.task_execution import file_delete_resume, file_deletions

    e, files, create = fixture
    names = ["北区/报表.csv", "南区/报表.csv", "换\n行/报表.csv"]
    paths = [create(name) for name in names]
    if mode == "compat":
        result = await e.execute("file_delete", {"files": names})
        e._record_deleted_files.assert_called_once_with([
            {"raw": str(path), "resolved": str(path)} for path in paths
        ])
    else:
        items = [
            {"index": index, "oss_object_key": str(index), "manifest": {
                "workspace_path": names[index], "version": list(file_version(path)),
                "sha256": content_digest(path),
            }}
            for index, path in enumerate(paths)
        ]
        proof = {"operation_id": "a" * 64, "native_id": str(uuid4()), "items": items}
        from services.tools.file_calls import resolve_file_call
        prepared = resolve_file_call(e, "file_delete", {"files": names}, files=files)
        await prepared.prepare()
        if mode == "native":
            session = SimpleNamespace(bound=proof, intent={"items": [i["manifest"] for i in items]},
                                      backup=AsyncMock(), dispatch=AsyncMock(), authorize=AsyncMock(),
                                      complete_item=AsyncMock())
            bucket = Mock()
            bucket.put_object_from_file.return_value.etag = bucket.get_object_meta.return_value.etag = "v1"
            monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
            result = await file_deletions.delete(files, prepared, session)
            assert session.complete_item.await_count == len(paths)
        else:
            lifecycle = SimpleNamespace(call=SimpleNamespace(call_id="resume"))
            grant = {"outcome": "ready", "native_id": proof["native_id"], "dispatch_token": "token"}
            monkeypatch.setattr(file_delete_resume, "rpc", AsyncMock(return_value=grant))
            e.db = Mock()
            e.db.rpc.return_value.execute.return_value.data = {"outcome": "recorded"}
            result = await file_delete_resume.execute_remaining(
                files, prepared, {"lifecycle": lifecycle, "proof": proof, "items": items[1:]})
            assert paths[0].exists() and names[0] not in result.summary
            assert e.db.rpc.call_count == 2
            paths = paths[1:]
    assert all(not path.exists() for path in paths)
    assert str(files.workspace_root) not in result.summary and "org/o1/u1" not in result.summary
    assert "南区/报表.csv" in result.summary and "换\\n行/报表.csv" in result.summary
    if mode != "resume":
        assert "北区/报表.csv" in result.summary


@pytest.mark.parametrize("change", ["denied", "replaced"])
async def test_delete_resume_rechecks_second_item_after_first_completion(fixture, monkeypatch, change):
    from services.file_resources import content_digest, file_version
    from services.task_execution import file_delete_resume
    from services.task_execution.contracts import TaskError

    e, files, create = fixture
    first, second = create("a.csv"), create("b.csv")
    items = [
        {"index": i, "manifest": {"workspace_path": path.name, "version": list(file_version(path)),
                                  "sha256": content_digest(path)}}
        for i, path in enumerate([first, second], start=1)
    ]
    proof = {"operation_id": "b" * 64, "native_id": str(uuid4())}
    from services.tools.file_calls import resolve_file_call
    prepared = resolve_file_call(e, "file_delete", {"files": ["a.csv", "b.csv"]}, files=files)
    await prepared.prepare()
    lifecycle = SimpleNamespace(call=SimpleNamespace(call_id="resume"))
    e.db = Mock()
    e.db.rpc.return_value.execute.return_value.data = {"outcome": "recorded"}

    async def authorize(*args, p_item_index, **kwargs):
        if p_item_index == 2:
            if change == "denied":
                return {"outcome": "denied"}
            second.write_text("replacement")
        return {"outcome": "ready", "native_id": proof["native_id"], "dispatch_token": "token"}

    monkeypatch.setattr(file_delete_resume, "rpc", authorize)
    error, code = ((TaskError, "TASK_FILE_RESUME_DISPATCH_DENIED") if change == "denied"
                   else (FileTargetError, "RESOURCE_CHANGED"))
    with pytest.raises(error, match=code):
        await file_delete_resume.execute_remaining(
            files, prepared, {"lifecycle": lifecycle, "proof": proof, "items": items})
    assert not first.exists()
    assert second.read_text() == ("replacement" if change == "replaced" else "x\n1\n")
    e.db.rpc.assert_called_once()
    assert e.db.rpc.call_args.args[1]["p_item_index"] == 1


@pytest.mark.parametrize("removed", [False, True])
async def test_delete_io_error_reports_uncertainty_without_resubmission(fixture, monkeypatch, removed):
    import os

    e, _, create = fixture
    first, second, third = [create(name) for name in ("a.csv", "b.csv", "c.csv")]
    remove = os.remove

    def fail_second(path):
        if Path(path) == second:
            if removed:
                remove(path)
            raise OSError(5, "synthetic IO failure", path)
        remove(path)

    attempted = Mock(side_effect=fail_second)
    monkeypatch.setattr("services.agent.file_delete_mixin.os.remove", attempted)
    result = await e.tool_runtime.execute("file_delete", {"files": ["a.csv", "b.csv", "c.csv"]})
    assert result.execution.handler_started and result.outcome == "uncertain"
    assert result.business_facts()["business_status"] == "unknown"
    assert result.recovery_code == "TOOL_OUTCOME_UNKNOWN"
    assert result.error.retryable is False and not result.error.safe_to_retry
    for consumer in ("chat", "tool_loop"):
        message = result.model_content(consumer)
        if isinstance(message, list):
            message = "\n".join(block["text"] for block in message)
        assert "TOOL_OUTCOME_UNKNOWN" in message
        assert "不要重复" in message and "删除结果未明：b.csv" in message
        assert "✓ a.csv" in message and "未执行：c.csv" in message
        assert str(second) not in message
    assert not first.exists() and second.exists() != removed and third.exists()
    assert attempted.call_count == 2
    e._record_deleted_files.assert_called_once_with([{"raw": str(first), "resolved": str(first)}])


@pytest.mark.parametrize("route", ["native", "resume", "compat"])
@pytest.mark.parametrize("change", ["removed", "expired", "principal", "manifest", "unchanged"])
async def test_delete_rechecks_authority_after_wait(fixture, monkeypatch, tmp_path, route, change):
    from unittest.mock import patch
    from services.tools.file_calls import active_file_call
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    from services.task_execution import file_deletions as native, file_delete_resume as resume

    owner, files, create = fixture
    source = create("report.csv")
    rules = (ResourceRule(("delete",), directories=(".",)),)
    owner.resource_access_boundary = ResourceAccessBoundary(rules, "test", True)
    bucket = Mock()
    bucket.put_object_from_file.return_value.etag = bucket.get_object_meta.return_value.etag = "v1"
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    module = native if route == "native" else resume
    monkeypatch.setattr(module, "snapshot_path", lambda *a, **kw: tmp_path / "placeholder")
    monkeypatch.setattr(native, "copy_snapshot", Mock())
    monkeypatch.setattr(module, "cleanup", Mock())

    async def authorize(*args, **kwargs):
        if change == "removed":
            owner.resource_access_boundary = None
        elif change == "expired":
            owner.resource_access_boundary = ResourceAccessBoundary(rules, "test", True, 1)
        elif change == "principal":
            owner.workspace_user_id = "changed"
        elif change == "manifest":
            owner.resource_manifest = SimpleNamespace(allowed_paths=())
        return {"outcome": "ready", "native_id": "native"}

    approval = AsyncMock(side_effect=authorize)
    monkeypatch.setattr(resume, "rpc", approval)

    def proof(operation):
        _, version, digest = operation.versions[0]
        monkeypatch.setattr(module, "content_digest", lambda *args: digest)
        manifest = dict(workspace_path=source.name, version=list(version), sha256=digest)
        item = dict(index=0, manifest=manifest, oss_object_key="test")
        return dict(operation_id="operation", native_id="native", items=[item])

    async def prepare(executor, arguments, operation):
        if route == "compat":
            await approval()
            return None
        data = proof(operation)
        return SimpleNamespace(bound=data, intent=data, backup=AsyncMock(),
                               dispatch=AsyncMock(), authorize=approval)

    monkeypatch.setattr(native, "prepare", prepare)
    if route == "resume":
        original = owner._handlers["file_delete"]

        async def handler(*args, **kwargs):
            operation = active_file_call("file_delete")
            data = proof(operation)
            lifecycle = SimpleNamespace(call=SimpleNamespace(call_id="test"))
            operation._native_delete_resume = dict(lifecycle=lifecycle, proof=data, items=data["items"])
            return await original(*args, **kwargs)

        owner._handlers["file_delete"] = handler
    sink = Mock(side_effect=OSError("synthetic stop"))
    with patch("os.rename", sink), patch("os.remove", sink):
        result = await owner.tool_runtime.execute("file_delete", {"files": [source.name]})
    approval.assert_awaited_once()
    assert sink.call_count == (change in {"unchanged", "manifest"})
    assert result.is_failure and not result.error.safe_to_retry
    if route != "compat" or change in {"unchanged", "manifest"}:
        assert result.business_facts()["business_status"] == "unknown"
    if route == "resume":
        complete = AsyncMock(return_value={"outcome": "uncertain"})
        monkeypatch.setattr(resume, "rpc", complete)
        await resume.complete_resume(SimpleNamespace(call=SimpleNamespace(call_id="test")), result)
        assert complete.await_args.kwargs["p_status"] == "uncertain"
    owner._record_deleted_files.assert_not_called()
    assert source.is_file()
