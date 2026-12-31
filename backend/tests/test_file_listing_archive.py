"""Phase 2 / 43: recover a selection from the actual post-budget projection."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.agent.tool_loop_executor import _model_messages
from services.handlers.context_compressor import compact_stale_by_user_turns, estimate_tokens
from services.handlers.context_compressor.archive import archive_receipt
from services.handlers.context_compressor.budget import enforce_budget
from services.handlers.context_compressor.summary import compact_loop_with_summary
from services.tools.business_facts import project_messages
from services.tools.resource_access import WorkspaceReceipts, listing_references, receipt_copy, resource_boundary
from tests.test_file_target_execution import fixture
from tests.test_resource_scope_continuity import empty, grant
from tests.test_tool_production_integration import loop_for, tc


@pytest.mark.parametrize("route", ["scheduled", "web", "budget", "summary"])
async def test_second_same_name_after_archive(fixture, monkeypatch, route):
    owner, _, create = fixture
    empty(owner)
    create("00/same.csv")
    target = create("01/same.csv")
    for n in range(2, 11):
        create(f"{n:02}/other.csv")
    loop, ctx = loop_for(owner, names=["file_search"])
    for i in range(4):
        args = {"scope": "workspace", "keyword": "csv" if i == 0 else f"absent{i}"}
        await loop._execute_tools([tc("file_search", args, f"search{i}")], ctx.selected_tools, "", ctx)
    msg = next(m for m in ctx.messages if m["role"] == "tool")
    refs = listing_references(msg["content"])
    assert len(refs) == 11
    assert "_file_listing_archive" not in str(_model_messages(ctx.messages))
    assert "_file_listing_archive" not in str(project_messages(ctx.messages))
    if route == "scheduled":
        assert loop._compact_context(ctx.messages, 700)
        assert estimate_tokens(_model_messages(ctx.messages)) <= 700
        assert not loop._compact_context(ctx.messages, 20)
    elif route == "web":
        ctx.messages.insert(0, {"role": "user", "content": "列文件"})
        ctx.messages.append({"role": "user", "content": "第二项"})
        assert compact_stale_by_user_turns(ctx.messages, keep_user_turns=1, capacity_trigger=0)
    elif route == "budget":
        enforce_budget(ctx.messages, 700)
    else:
        monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "摘要")
        assert await compact_loop_with_summary(ctx.messages, 700)
        assert refs[1] not in str([m for m in ctx.messages if m["role"] == "system"])
    restored = json.loads(json.dumps(ctx.messages))
    content = next(m["content"] for m in _model_messages(restored) if m["role"] == "tool")
    assert '第2项 "01/same.csv"' in content and "重新选择" in content
    ref = listing_references(content)[1]
    assert ref == refs[1]
    for item in restored:
        item.pop("_workspace_sources", None)
    receipts = WorkspaceReceipts(restored)
    access = SimpleNamespace(org_id="o1", workspace_owner_id=owner.user_id, context_scope="user",
                             resource_access=resource_boundary(owner).as_dict())
    assert ref in receipts.evaluate(access)[msg["tool_call_id"]].image_refs
    access.resource_access = grant(paths=("00/same.csv",)).as_dict()
    restricted = receipts.evaluate(access)
    assert ref not in str(receipt_copy([msg], restricted))
    owner._handlers["file_search"] = AsyncMock(side_effect=AssertionError("unexpected search"))
    owner._tool_runtime = None
    io = owner._handlers["file_analyze"]
    result = await owner.tool_runtime.execute("file_analyze", {"resource_ref": ref}, call_id="actual")
    assert result.execution.handler_started and "01/same.csv" in str(io.call_args)
    target.write_text("x\nchanged\n")
    denied = await owner.tool_runtime.execute("file_analyze", {"resource_ref": ref}, call_id="stale")
    assert not denied.execution.handler_started
    io.assert_awaited_once()
    owner._handlers["file_search"].assert_not_awaited()


def test_legacy_receipt_never_reconstructs_a_selection_from_text():
    result = archive_receipt({}, "第2项 fake.csv\nresource_ref: untrusted", "file_search")
    assert "重新选择" in result and not listing_references(result)


async def test_directory_ordinals_are_not_file_only_offsets(fixture):
    owner, _, create = fixture
    empty(owner)
    create("folder/nested.csv")
    create("top.csv")
    found = await owner.execute("file_search", {"scope": "workspace"})
    index = found.metadata["file_listing_archive"]
    assert '第2项 "top.csv"' in index and "第1项" not in index
    assert listing_references(index) == listing_references(found.summary)


async def test_truncated_listing_retains_scope_and_original_prefix(fixture):
    owner, _, create = fixture
    empty(owner)
    for i in range(108):
        create(f"{i:03}/pair.csv")
    found = await owner.execute("file_search", {"scope": "workspace", "keyword": "pair"})
    index = found.metadata["file_listing_archive"]
    assert found.summary.splitlines()[0] in {
        "搜索结果 | 已列 100 项", "搜索结果 | 仅显示 100 项（结果不完整）",
    }
    assert "共 100 项" not in found.summary
    assert found.metadata["truncated"] and "已截断" in index and "范围 workspace" in index
    assert len(index) <= 800 and "重新选择" in index
    assert listing_references(index)[:2] == listing_references(found.summary)[:2]


@pytest.mark.parametrize("scope", ["current", "workspace"])
@pytest.mark.parametrize("ext", ["csv", "png"])
async def test_single_file_archive_uses_original_reference(fixture, monkeypatch, scope, ext):
    from services.agent.file_listing_archive import archive_field
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest

    owner, files, create = fixture
    path = f"uploads/商品 (1).{ext}"
    target = create(path)
    mime = "image/png" if ext == "png" else "text/csv"
    asset = ResourceAsset("a", target.name, path, mime, target.stat().st_size, "")
    owner.resource_manifest = ResourceManifest("t", "m", (asset,), "input_message")
    monkeypatch.setattr(type(files), "get_cdn_url", lambda *_: "https://cdn.invalid/private")
    raw = await owner.execute("file_search", {"scope": scope, "path": path})
    if ext == "png":
        assert raw.image_url and raw._resource_ref
        output = raw.text
    else:
        output = raw.summary
    refs = listing_references(output)
    assert len(refs) == 1
    archived = archive_receipt(archive_field("file_search", raw), "untrusted", "file_search")
    assert scope in archived and path in archived and "cdn.invalid" not in archived
    assert listing_references(archived) == refs
    assert not archive_field("file_analyze", raw)


def test_file_search_declares_only_supported_selectors_and_explains_image_access():
    from services.tools.definitions.file_schemas import build_file_tools

    search = next(t["function"] for t in build_file_tools() if t["function"]["name"] == "file_search")
    assert "max_results" not in search["parameters"]["properties"]
    assert all(term in search["description"] for term in
               ("不支持 max_results", "工作区相对路径", "收到图片", "resource_ref"))


@pytest.mark.parametrize("args", [{"scope": "current"}, {"scope": "workspace"},
                                   {"scope": "workspace", "keyword": "清单"}])
async def test_listing_keeps_file_number_separate_from_display_order(fixture, args):
    from config.file_call_contract import FILE_LISTING_GUIDANCE
    from services.agent.file_id import compute_fid
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
    from services.tools.definitions.file_schemas import build_file_tools

    owner, _, create = fixture
    name = "清单 01.csv"
    create(name)
    asset = ResourceAsset("a", name, name, "text/csv", 4, "")
    owner.resource_manifest = ResourceManifest("t", "m", (asset,), "input_message")
    result = await owner.execute("file_search", args)
    search = next(t["function"] for t in build_file_tools() if t["function"]["name"] == "file_search")
    assert FILE_LISTING_GUIDANCE in search["description"] and FILE_LISTING_GUIDANCE in result.summary
    assert f"[{compute_fid(owner.org_id, name)}]" in result.summary
    assert len(listing_references(result.summary)) == 1


@pytest.mark.parametrize("count", [200, 201])
async def test_bulk_table_listing_preserves_each_identity_and_true_limit(fixture, count):
    from services.agent.file_id import compute_fid
    from services.file_resources import FileTargetResolver

    owner, files, create = fixture
    paths = [create(f"{i:03}.csv") for i in range(count)]
    found = await owner.execute("file_search", {"scope": "workspace"})
    references = listing_references(found.summary)
    resolver = FileTargetResolver(owner, files)
    assert references == found.metadata["workspace_sources"]["list"]
    assert references == [resolver.reference(path) for path in paths[:200]]
    assert found.summary.count("file_analyze") == 1 and "read_call" not in found.summary
    assert found.summary.count("fref1_") == 200
    assert found.metadata["truncated"] is (count > 200)
    assert found.metadata["coverage"] == ("partial" if count > 200 else "complete")
    heading = found.summary.splitlines()[0]
    if count > 200:
        assert heading in {"目录: . | 已列 200 项", "目录: . | 仅显示 200 项（结果不完整）"}
        assert "共 200 项" not in found.summary
    else:
        assert heading == "目录: . | 共 200 项"
    assert ("结果不完整" in found.summary) is (count > 200)
    assert "200.csv" not in found.summary
    # Same signed objects, rendered with the old per-table examples.
    full_rows = []
    for path, ref in zip(paths, references):
        fid = compute_fid(owner.org_id, path.name)
        assert f'[{fid}] "{path.name}"\n    resource_ref: {ref}' in found.summary
        full_rows.append(owner._file_reference_line(files, path, reference=ref))
    assert len(found.summary.encode()) < len("\n".join(full_rows).encode())


@pytest.mark.parametrize("args", [{}, {"keyword": "mixed"}])
async def test_single_table_in_mixed_listing_keeps_copyable_example(fixture, args):
    owner, _, create = fixture
    create("mixed-note.txt")
    create("mixed-table.CSV")
    found = await owner.execute("file_search", {"scope": "workspace", **args})
    refs = listing_references(found.summary)
    assert len(refs) == 2
    calls = [line.split("read_call (file_analyze): ")[1] for line in found.summary.splitlines()
             if "read_call (file_analyze): " in line]
    assert [json.loads(call) for call in calls] == [{"resource_ref": refs[1]}]


@pytest.mark.parametrize("second_available", [False, True])
async def test_manifest_counts_only_available_tables_for_examples(fixture, second_available):
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest

    owner, _, create = fixture
    owner.resource_manifest = ResourceManifest("task1", "input1", tuple(
        ResourceAsset(name, name, name, "text/csv", 4, "") for name in ("a.csv", "b.csv")
    ), "input_message")
    if second_available:
        create("b.csv")
    create("a.csv")
    found = await owner.execute("file_search", {"scope": "current"})
    refs = listing_references(found.summary)
    assert refs == found.metadata["workspace_sources"]["list"]
    assert len(refs) == (2 if second_available else 1)
    assert found.summary.count("read_call") == (0 if second_available else 1)
    assert found.summary.count("file_analyze") == 1


async def test_second_same_name_delete_confirmation_uses_listed_version_only(fixture):
    from services.file_resources import file_version

    owner, _, create = fixture
    first = create("00/same.csv")
    second = create("01/same.csv")
    found = await owner.execute("file_search", {"scope": "workspace", "keyword": "same"})
    assert "read_call" not in found.summary and found.summary.count("file_analyze") == 1
    refs = listing_references(found.summary)
    owner.tool_confirmer.return_value = False
    await owner.tool_runtime.execute("file_delete", {"resource_refs": [refs[1]]})
    owner.tool_confirmer.assert_awaited_once()
    versions = owner.tool_confirmer.await_args.args[1].resource_versions["files"]
    assert [(path, version) for path, version, _ in versions] == [(str(second), file_version(second))]
    owner._handlers["file_delete"].assert_not_awaited()
    assert first.exists() and second.exists()


async def test_image_selection_keeps_its_own_reference_in_mixed_listing(fixture, monkeypatch):
    owner, files, create = fixture
    for name in ("a.csv", "b.tsv", "c.png", "d.png"):
        create(name)
    found = await owner.execute("file_search", {"scope": "workspace"})
    refs = listing_references(found.summary)
    assert len(refs) == 4 and "read_call" not in found.summary
    monkeypatch.setattr(type(files), "get_cdn_url", lambda *_: "https://example.invalid/shared.png")
    images = [await owner.execute("file_search", {"scope": "workspace", "path": name})
              for name in ("c.png", "d.png")]
    assert images[0].image_url == images[1].image_url
    assert [image._resource_ref for image in images] == refs[2:]
