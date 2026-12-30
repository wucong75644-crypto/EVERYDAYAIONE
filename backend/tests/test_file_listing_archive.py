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
    assert found.metadata["truncated"] and "已截断" in index and "范围 workspace" in index
    assert len(index) <= 800 and "重新选择" in index
    assert listing_references(index)[:2] == listing_references(found.summary)[:2]
