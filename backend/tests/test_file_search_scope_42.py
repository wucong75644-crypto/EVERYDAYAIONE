"""Search query scope across preparation, dispatch and the real handler."""
import os
from pathlib import Path
from time import perf_counter

import pytest

from services.tools.file_calls import PreparedFileCall, resolve_file_call
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
from tests.test_file_search_protocol_08 import manifest
from tests.test_file_target_execution import fixture


@pytest.fixture
def scanned(monkeypatch):
    visits = []
    scan = os.scandir
    listing = os.listdir

    def observe(path):
        visits.append(path)
        return scan(path)

    def observe_listing(path):
        visits.append(path)
        return listing(path)

    monkeypatch.setattr(os, "scandir", observe)
    monkeypatch.setattr(os, "listdir", observe_listing)
    return visits


@pytest.mark.parametrize("depth_count", [0, 50])
async def test_listing_inventory_and_dispatch_only_visit_children(fixture, scanned, depth_count):
    e, files, create = fixture
    first = create("reports/first.csv")
    second = create("reports/second.csv")
    deep = first.parent / "archive" / "old"
    deep.mkdir(parents=True)
    for i in range(depth_count):
        create(f"reports/archive/old/item{i}.csv")

    args = {"path": "reports", "scope": "workspace"}
    call = resolve_file_call(e, "file_search", args, files=files)
    visits = []
    for stage in (call.prepare, call.verify):
        scanned.clear()
        start = perf_counter()
        await stage()
        visits.append([Path(p) for p in scanned])
        print(f"{stage.__name__} nested={depth_count} scans={len(scanned)} "
              f"versions={len(call.versions)} elapsed={(perf_counter()-start)*1000:.2f}ms")
    assert visits == [[first.parent], [first.parent]]
    assert {Path(version[0]) for version in call.versions} == {first.parent, first, second, deep.parent}
    scanned.clear()
    result = await e.execute("file_search", args)
    assert result.status == "success" and "first.csv" in result.summary and "second.csv" in result.summary
    assert "archive/" in result.summary and "item" not in result.summary
    assert all(Path(p) == first.parent for p in scanned)


@pytest.mark.parametrize("selector", [{"keyword": "item"}, {"file_pattern": "*.csv"}])
async def test_recursive_search_still_finds_deep_files(fixture, selector):
    e, _, create = fixture
    create("reports/archive/old/item.csv")
    create("elsewhere/item.csv")
    result = await e.execute("file_search", {**selector, "path": "reports"})
    assert result.status == "success" and "item.csv" in result.summary and "elsewhere" not in result.summary


@pytest.mark.parametrize("path,scope", [("reports/item.csv", "workspace"), ("./item.csv", "workspace"),
                                        ("item.csv", "current")])
async def test_exact_path_and_current_do_not_scan_workspace(fixture, scanned, path, scope):
    e, files, create = fixture
    selected = create("reports/item.csv")
    create("item.csv")
    manifest(e, files, [selected])
    scanned.clear()
    result = await e.execute("file_search", {"scope": scope, "path": path})
    assert result.status == "success"
    assert not scanned


@pytest.mark.parametrize("change,code", [
    ("duplicate", "RESOURCE_AMBIGUOUS"), ("replacement", "RESOURCE_CHANGED"),
    ("version", "RESOURCE_CHANGED"), ("revoked", "RESOURCE_ACTION_DENIED"),
])
async def test_recheck_name_before_dispatch(fixture, monkeypatch, change, code):
    e, _, create = fixture
    original = create("reports/item.csv")
    prepare = PreparedFileCall.prepare

    async def prepare_then_change(call):
        await prepare(call)
        if change == "revoked":
            e.resource_access_boundary = ResourceAccessBoundary(
                (ResourceRule(("list",), directories=("other",)),), "test", True)
        elif change == "version":
            original.write_text("updated")
        else:
            if change == "replacement":
                original.unlink()
            create("archive/deep/item.csv")

    monkeypatch.setattr(PreparedFileCall, "prepare", prepare_then_change)
    result = await e.tool_runtime.execute("file_search", {"path": "item.csv", "scope": "workspace"})
    assert not result.execution.handler_started
    assert code in str(result.exception)


async def test_root_listing_cache_tracks_visible_entries_only(fixture):
    from services.agent.tool_result_cache import ToolResultCache
    e, _, create = fixture
    top = create("item.csv")
    deep = create("archive/old/item.csv")
    cache = ToolResultCache()

    async def listing():
        return await e.tool_runtime.execute("file_search", {}, cache=cache)

    initial = await listing()
    assert initial.status == "success" and initial.execution.handler_started
    deep.write_text("new content")
    assert (await listing()).execution.cached
    top.write_text("new version")
    updated = await listing()
    assert updated.execution.handler_started and updated.raw.summary != initial.raw.summary
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("list",), directories=("archive",)),), "test", True)
    restricted = await listing()
    assert restricted.execution.handler_started and "item.csv" not in restricted.raw.summary


async def test_browse_listing_and_versions_have_same_authorized_children(fixture):
    e, files, create = fixture
    visible = create("allowed.csv")
    display_only_dir = create("node_modules/opaque.csv").parent
    create("private.csv")
    create("staging/hidden.csv")
    create(".hidden.csv")
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("list",), paths=("allowed.csv", "node_modules/opaque.csv", ".hidden.csv")),),
        "test", True)
    call = resolve_file_call(e, "file_search", {}, files=files)
    await call.prepare()
    assert {Path(v[0]) for v in call.versions} == {visible.parent, visible, display_only_dir}
    result = await e.execute("file_search", {})
    assert result.status == "success" and "allowed.csv" in result.summary and "node_modules/" in result.summary
    assert all(name not in result.summary for name in ("private.csv", "opaque.csv", "staging", ".hidden.csv"))


@pytest.mark.parametrize("scope", ["current", "workspace"])
async def test_cancellation_after_preparation_never_dispatches(fixture, monkeypatch, scope):
    import asyncio
    from unittest.mock import AsyncMock
    e, files, create = fixture
    manifest(e, files, [create("reports/item.csv")])
    e.cancellation_event = asyncio.Event()
    e._handlers["file_search"] = AsyncMock(wraps=e._handlers["file_search"])
    prepare = PreparedFileCall.prepare

    async def cancel_after_preparation(call):
        await prepare(call)
        e.cancellation_event.set()

    monkeypatch.setattr(PreparedFileCall, "prepare", cancel_after_preparation)
    with pytest.raises(asyncio.CancelledError):
        await e.tool_runtime.execute("file_search", {"scope": scope})
    e._handlers["file_search"].assert_not_awaited()


@pytest.mark.parametrize("kind", ["blocked", "symlink", "directory_symlink"])
async def test_unsafe_children_do_not_hide_legal_siblings(fixture, kind):
    e, files, create = fixture
    allowed = create("reports/public.csv")
    if kind == "blocked":
        create("reports/private.pem")
    else:
        sibling = create("archive/private.csv")
        (allowed.parent / "private-link").symlink_to(
            sibling.parent if kind == "directory_symlink" else sibling)
    args = {"path": "reports"}
    call = resolve_file_call(e, "file_search", args, files=files)
    await call.prepare()
    assert {Path(v[0]) for v in call.versions} == {allowed.parent, allowed}
    result = await e.execute("file_search", args)
    assert result.status == "success" and "public.csv" in result.summary and "private" not in result.summary


async def test_bare_name_discovery_and_recheck_each_scan_once(fixture, scanned):
    e, _, create = fixture
    target = create("reports/balance sheet.csv")
    create("archive/balancesheet.csv")
    scanned.clear()
    result = await e.execute("file_search", {"path": target.name})
    assert result.status == "success" and "reports/balance sheet.csv" in result.summary
    assert [Path(p) for p in scanned].count(target.parent.parent) == 2


@pytest.mark.parametrize("change", ["replace", "revoke"])
async def test_old_attachment_reference_never_redirects_to_a_namesake(fixture, change):
    import re
    e, files, create = fixture
    original = create("a/selected.csv")
    other = create("b/selected.csv")
    manifest(e, files, [original, other])
    found = await e.execute("file_search", {"scope": "current", "path": "a/selected.csv"})
    assert found.status == "success"
    ref = re.search(r"resource_ref: (\S+)", found.summary)[1]
    if change == "replace":
        original.write_text("different version")
    else:
        e.resource_access_boundary = ResourceAccessBoundary(
            (ResourceRule(("list", "read"), directories=("b",)),), "test", True)
    result = await e.tool_runtime.execute("file_analyze", {"scope": "current", "resource_ref": ref})
    assert not result.execution.handler_started
    assert ("RESOURCE_CHANGED" if change == "replace" else "RESOURCE_ACTION_DENIED") in str(result.exception)


@pytest.mark.parametrize("scope", ["current", "workspace"])
@pytest.mark.parametrize("selector", [{"path": " report.csv"}, {"file_pattern": " *.csv"},
                                      {"keyword": " report"}])
async def test_exact_selector_preserves_edge_spaces(fixture, scope, selector):
    from services.tools.resource_access import listing_references
    e, files, create = fixture
    target = create(" report.csv")
    manifest(e, files, [target, create("report.csv")])
    result = await e.execute("file_search", {"scope": scope, **selector})
    ref, = listing_references(result.summary)
    prepared = resolve_file_call(e, "file_analyze", {"resource_ref": ref})
    assert prepared.targets[0].path == target


async def test_list_only_does_not_advertise_a_read(fixture):
    e, _, create = fixture
    create("a.csv")
    create("b.csv")
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("list",), directories=(".",)),), "test", True)
    result = await e.execute("file_search", {"scope": "workspace", "file_pattern": "*.csv"})
    assert "未获得读取权限" in result.summary and "file_analyze" not in result.summary
    assert result.status == "success" and "resource_ref" in result.summary


@pytest.mark.parametrize("scope", ["current", "workspace"])
async def test_trailing_space_in_folder_selector_is_not_discarded(fixture, scope):
    from services.tools.resource_access import listing_references
    e, files, create = fixture
    target = create("reports /item.csv")
    manifest(e, files, [target, create("reports/item.csv")])
    result = await e.execute("file_search", {"scope": scope, "path": "reports ", "file_pattern": "*.csv"})
    ref, = listing_references(result.summary)
    assert resolve_file_call(e, "file_analyze", {"resource_ref": ref}).targets[0].path == target


@pytest.mark.parametrize("selector", [{"keyword": "REPort"}, {"file_pattern": "sales/report*.csv"}])
@pytest.mark.parametrize("change", ["unrelated", "append", "same_name", "delete", "replace", "revoke"])
async def test_filtered_search_rechecks_all_matches_including_beyond_first_page(
        fixture, monkeypatch, selector, change):
    e, files, create = fixture
    monkeypatch.setattr("services.file_executor._MAX_SEARCH_RESULTS", 1)
    create("sales/report1.csv")
    last = create("sales/report2.csv")
    other = create("sales/other.csv")
    call = resolve_file_call(e, "file_search", selector, files=files)
    await call.prepare()
    if change == "unrelated":
        other.write_text("different")
        create("sales/unrelated.txt")
        await call.verify()
        return
    if change == "append":
        create("sales/report3.csv")
    elif change == "same_name":
        create("sales/reports/report1.csv")
    elif change == "delete":
        last.unlink()
    elif change == "replace":
        other.replace(last)
    else:
        e.resource_access_boundary = ResourceAccessBoundary((), "revoked", True)
    if change == "revoke":
        with pytest.raises(PermissionError, match="RESOURCE_ACTION_DENIED"):
            call.recheck_access(force=True)
    else:
        from services.file_resources import FileTargetError
        with pytest.raises(FileTargetError, match="RESOURCE_CHANGED"):
            await call.verify()


async def test_unrelated_insertion_refreshes_coverage_before_cache_hit(fixture, monkeypatch):
    from services.agent.tool_result_cache import ToolResultCache
    e, _, create = fixture
    create("reports/report.csv")
    cache = ToolResultCache()

    async def search():
        return await e.tool_runtime.execute("file_search", {"keyword": "report"}, cache=cache)

    first = await search()
    assert "完整文件清单" in first.raw.summary and "直属条目已全部列出" in first.raw.summary
    assert (await search()).execution.cached
    prepare = PreparedFileCall.prepare

    async def insert_after_preparation(call):
        await prepare(call)
        create("reports/other.csv")

    with monkeypatch.context() as patch:
        patch.setattr(PreparedFileCall, "prepare", insert_after_preparation)
        updated = await search()
    assert updated.execution.handler_started and updated.status == "success"
    assert "完整文件清单" not in updated.raw.summary and "直属条目已全部列出" not in updated.raw.summary
    cached = await search()
    assert cached.execution.cached and cached.raw.summary == updated.raw.summary


async def test_filtered_search_cache_tracks_coverage_without_directory_hits(fixture):
    from services.agent.tool_result_cache import ToolResultCache
    e, _, create = fixture
    create("archive/report.csv")
    cache = ToolResultCache()

    async def search():
        return await e.tool_runtime.execute("file_search", {"keyword": "report"}, cache=cache)

    assert "完整文件清单" in (await search()).raw.summary
    unrelated = create("archive/other.txt")
    partial = await search()
    assert partial.execution.handler_started and "完整文件清单" not in partial.raw.summary
    unrelated.write_text("not relevant")
    assert (await search()).execution.cached
    unrelated.unlink()
    assert "完整文件清单" in (await search()).raw.summary


async def test_content_search_still_checks_unmatched_names(fixture):
    from services.file_resources import FileTargetError
    e, files, create = fixture
    path = create("archive/other.txt")
    call = resolve_file_call(e, "file_search", {"keyword": "report", "search_content": True}, files=files)
    await call.prepare()
    path.write_text("report")
    with pytest.raises(FileTargetError, match="RESOURCE_CHANGED"):
        await call.verify()
