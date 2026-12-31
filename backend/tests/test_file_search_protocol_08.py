"""Full names -> scoped identity -> confirmed action, across public entrances."""
import re
from unittest.mock import AsyncMock

import pytest

from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
from tests.test_file_target_execution import fixture
from tests.test_tool_production_integration import invoke, tc

NAME = "6月23日各平台订单周同比_c7a21c.xlsx"
SPACED = "6 月 23 日各平台订单周同比_c7a21c.xlsx"


def manifest(e, files, paths):
    e.resource_manifest = ResourceManifest("task1", "input1", tuple(
        ResourceAsset(str(i), p.name, str(p.relative_to(files.workspace_root)),
                      "application/octet-stream", p.stat().st_size, "")
        for i, p in enumerate(paths)), "input_message")


def test_file_lookup_terms_share_one_visible_definition():
    from services.handlers.chat.content_tools import discover
    from tests.test_tool_policy import context

    visible = context()
    revoked = context(authorized_tool_names=frozenset())
    exact, = discover(visible, "file_search")
    for term in ("文件搜索", "文件检索", "搜文件", "按文件名查找", "查找附件", "列目录", "查看文件名", "文件列表"):
        assert discover(visible, term)[0] == exact
        assert discover(revoked, term) == []
    analysis, = discover(visible, "file_analyze")
    assert analysis in discover(visible, "查看文件名")
    for term in ("读取文件", "找回文件", "删除文件", "查看文件名对应的数据"):
        assert exact not in discover(visible, term)


def test_file_query_recovery_preserves_filters_and_requires_a_current_example():
    import json
    from services.tools import build_legacy_catalog
    from services.tools.definitions.recovery import recovery_guide
    from services.tools.model_contracts import offered_argument_error
    from tests.test_catalog_usage_24 import actor, lookup, offered

    registry = build_legacy_catalog()
    guide = lookup(registry, "file_search")
    invalid = {"query": "销售明细", "path": "上传/", "file_pattern": "*.csv"}
    receipt = json.loads(offered_argument_error("file_search", invalid, guide["parameters"], public=True))
    assert receipt["submission_state"] == "not_dispatched"
    receipt["argument_fields"] = frozenset(invalid)  # 与 Capture.reject 一致，不复制真实参数值
    page = recovery_guide(guide, receipt["code"], receipt)
    assert page["examples"]["invalid"]["arguments"] == invalid
    assert page["examples"]["valid"] == {"keyword": "销售明细", "path": "上传/", "file_pattern": "*.csv"}
    assert "examples" not in recovery_guide(guide, receipt["code"], dict(receipt, remaining=0))
    narrowed = offered(registry, "file_search", actor())
    del narrowed["parameters"]["properties"]["path"]
    limited = lookup(registry, "file_search", offers={"file_search": narrowed})
    assert "mixed" not in limited and limited["examples"] == guide["examples"]
    assert "examples" not in recovery_guide(limited, receipt["code"], receipt)


async def test_file_guide_can_narrow_truncated_results_without_reading(fixture, monkeypatch):
    from services.tools import build_legacy_catalog
    from tests.test_catalog_usage_24 import lookup

    e, files, create = fixture
    manifest(e, files, [create("历史/销售明细.csv")])
    create("上传/销售明细.csv", "PRIVATE_HEADER\n1\n")
    create("上传/销售明细.txt")
    create("上传/汇总.csv")
    monkeypatch.setattr("services.file_executor._MAX_SEARCH_RESULTS", 1)
    guide = lookup(build_legacy_catalog(), "file_search")
    broad = await e.execute("file_search", guide["examples"]["valid"])
    assert broad.metadata["coverage"] == "partial" and "结果不完整" in broad.summary
    args = guide["mixed"]["examples"]["valid"]
    narrowed = await e.execute("file_search", args)
    assert narrowed.metadata["coverage"] == "complete"
    assert "上传/销售明细.csv" in narrowed.summary and "resource_ref: fref1_" in narrowed.summary
    assert all(text not in narrowed.summary for text in ("历史/", "销售明细.txt", "汇总.csv", "PRIVATE_HEADER"))
    assert "read" not in narrowed.metadata["workspace_sources"]
    current = await e.execute("file_search", dict(args, scope="current"))
    assert current.status == "empty" and current.metadata["resource_scope"] == "current"
    assert "上传/销售明细.csv" not in current.summary


@pytest.mark.parametrize("scope", ["current", "workspace"])
@pytest.mark.parametrize("name", [NAME, SPACED])
async def test_full_name_uses_existing_scoped_identity(fixture, scope, name):
    e, files, create = fixture
    target = create("上传/2026-09/" + NAME)
    manifest(e, files, [target] if scope == "current" else [])
    result = await e.execute("file_search", {"path": name, "scope": scope})
    assert result.status == "success"
    assert "上传/2026-09/" + NAME in result.summary
    assert re.search(r"\[fid_[a-z0-9]{8}\]", result.summary)
    assert "resource_ref: fref1_" in result.summary
    assert target.exists()
    e.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("outcome", ["approved", "rejected", "timeout", "changed"])
async def test_name_search_then_reference_delete(fixture, monkeypatch, entry, outcome):
    e, files, create = fixture
    target = create("上传/2026-09/" + NAME)
    manifest(e, files, [])
    e._handlers["file_search"] = AsyncMock(wraps=e._handlers["file_search"])
    await invoke(entry, e, [tc("file_search", {"path": NAME, "scope": "workspace"}, "search")], monkeypatch)
    assert e._handlers["file_search"].await_count == 1
    # Read the real scoped result, not a hand-written replacement for the
    # search selector. Public execute has no caller-supplied result cache here.
    found = await e.execute("file_search", {"path": NAME, "scope": "workspace"})
    ref = re.search(r"resource_ref: (\S+)", found.summary)[1]
    if outcome == "rejected":
        e.tool_confirmer.return_value = False
    elif outcome == "timeout":
        e.tool_confirmer.side_effect = TimeoutError("confirmation expired")
    elif outcome == "changed":
        async def change(*_):
            target.write_text("changed after selection")
            return True
        e.tool_confirmer.side_effect = change
    output = await invoke(entry, e, [tc("file_delete", {"resource_refs": [ref]}, "delete")], monkeypatch)
    assert target.exists() is (outcome != "approved"), output
    assert e._handlers["file_delete"].await_count == (1 if outcome == "approved" else 0)
    assert e._record_deleted_files.call_count == (1 if outcome == "approved" else 0)
    assert e.tool_confirmer.await_count == 1


@pytest.mark.parametrize("scope", ["current", "workspace"])
@pytest.mark.parametrize("kind", ["same_name", "normalized_collision"])
async def test_ambiguous_name_is_not_swallowed_into_keyword_search(fixture, scope, kind):
    e, files, create = fixture
    first = create("a/销售报表.csv")
    second = create("b/" + ("销售报表.csv" if kind == "same_name" else "销售 报表.csv"))
    manifest(e, files, [first, second] if scope == "current" else [])
    name = "销售报表.csv" if kind == "same_name" else "销 售 报 表.csv"
    e._handlers["file_search"] = AsyncMock(wraps=e._handlers["file_search"])
    result = await e.tool_runtime.execute("file_search", {"path": name, "scope": scope})
    assert "RESOURCE_AMBIGUOUS" in str(result.exception)
    assert "a/销售报表.csv" in str(result.exception) and "b/" in str(result.exception)
    assert not result.execution.handler_started
    e._handlers["file_search"].assert_not_awaited()
    direct = await e._file_dispatch("file_search", {"path": name, "scope": scope})
    assert direct.status == "error" and direct.metadata["error_code"] == "RESOURCE_AMBIGUOUS"
    assert len(direct.metadata["candidates"]) == 2


@pytest.mark.parametrize("scope", ["current", "workspace"])
async def test_literal_spaces_win_before_normalized_candidates(fixture, scope):
    e, files, create = fixture
    target = create("a/销售 报表.csv")
    other = create("b/销售报表.csv")
    manifest(e, files, [target, other] if scope == "current" else [])
    found = await e.execute("file_search", {"path": target.name, "scope": scope})
    assert found.status == "success" and "a/销售 报表.csv" in found.summary
    assert "b/销售报表.csv" not in found.summary


async def test_explicit_wrong_path_never_falls_back_to_basename(fixture):
    e, _, create = fixture
    create("right/" + NAME)
    result = await e.execute("file_search", {"path": "wrong/" + NAME, "scope": "workspace"})
    assert result.status == "error" and "resource_ref:" not in result.summary


async def test_interactive_missing_scope_finds_workspace_and_empty_is_truthful(fixture):
    e, files, create = fixture
    create("上传/" + NAME)
    manifest(e, files, [])
    result = await e.execute("file_search", {"keyword": "c7a21c"})
    assert result.status == "success" and NAME in result.summary
    current = await e.execute("file_search", {"keyword": "c7a21c", "scope": "current"})
    assert current.status == "empty" and "当前任务资源" in current.summary
    assert current.metadata["resource_scope"] == "current"
    result = await e.execute("file_search", {"keyword": "not-a-file", "scope": "workspace"})
    assert result.status == "empty" and "工作区获准搜索范围" in result.summary
    assert result.metadata["resource_scope"] == "workspace"


async def test_search_name_does_not_enlarge_resource_authorization(fixture):
    e, files, create = fixture
    create("private/" + NAME)
    manifest(e, files, [])
    e.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("list",), directories=("allowed",)),), "test", True)
    e._handlers["file_search"] = AsyncMock(wraps=e._handlers["file_search"])
    result = await e.tool_runtime.execute("file_search", {"path": NAME, "scope": "workspace"})
    assert not result.execution.handler_started
    assert "private/" not in str(result.exception)
    e._handlers["file_search"].assert_not_awaited()


def test_model_scope_optional_and_legacy_validation_stays_compatible():
    from services.tools.catalog import definition_registry
    from services.agent.tool_args_validator import validate_tool_args
    spec = definition_registry().require("file_search")
    assert spec.to_schema()["function"]["parameters"].get("required", []) == []
    assert spec.to_legacy_validation_schema()["required"] == []
    # The execution compatibility facade continues to accept historical calls.
    assert validate_tool_args("file_search", {"keyword": "report"},
        [{"function": {"name": "file_search", "parameters": spec.to_legacy_validation_schema()}}]) == ({"keyword": "report"}, None)
    assert validate_tool_args("file_search", {"keyword": "report"}, [spec.to_schema()]) == ({"keyword": "report"}, None)


async def test_legacy_loop_calls_keep_original_optional_scope(fixture):
    from copy import deepcopy
    from tests.test_tool_production_integration import loop_for
    e, files, create = fixture
    create("uploads/" + NAME)
    manifest(e, files, [])
    loop, ctx = loop_for(e)
    tools = deepcopy(e.tool_runtime.advertised())
    next(t for t in tools if t["function"]["name"] == "file_search")["function"]["parameters"].pop("required", None)
    from tests.tool_runtime_support import sampled_attempt
    loop.consumed_attempt = sampled_attempt(tools)
    await loop._execute_tools([tc("file_search", {"scope": "workspace"}, "root")], tools, "", ctx)
    await loop._execute_tools([tc("file_search", {"path": "uploads/"}, "browse")], tools, "", ctx)
    output = [m["content"] for m in ctx.messages if m["role"] == "tool"][-1]
    assert NAME in output and "resource_ref: fref1_" in output


@pytest.mark.parametrize("scope", ["current", "workspace"])
async def test_full_name_miss_reports_effective_scope(fixture, scope):
    e, files, _ = fixture
    manifest(e, files, [])
    result = await e.tool_runtime.execute("file_search", {"path": NAME, "scope": scope})
    assert not result.execution.handler_started
    assert result.error.retry_context["effective_scope"] == scope


async def test_workspace_no_match_requires_native_evidence_and_current_scope(fixture):
    from types import SimpleNamespace
    from services.file_resources import result_sources, workspace_view
    from services.tools.resource_access import resource_boundary

    owner, _, create = fixture
    create("private/" + NAME)
    result = await owner.execute("file_search", {"keyword": "no-match-test", "scope": "workspace"})
    assert result.status == "empty"
    context = SimpleNamespace(resource_access=resource_boundary(owner).as_dict(),
                              org_id=None, workspace_owner_id=owner.user_id, context_scope="workspace")
    result.summary = "private/" + NAME
    proof = result_sources(result)
    safe = workspace_view(context, proof).replacement
    assert "未找到" in safe and NAME not in safe
    result.status = "success"
    assert "未找到" not in workspace_view(context, result_sources(result)).replacement
    for invalid in ({}, {**proof, "read": []}, {**proof, "scope_digest": "wrong"}):
        assert "未找到" not in workspace_view(context, invalid).replacement
    for boundary in (ResourceAccessBoundary(), ResourceAccessBoundary(
            (ResourceRule(("list",), paths=("another.txt",)),), "selection", True)):
        context.resource_access = boundary.as_dict()
        assert "未找到" not in workspace_view(context, proof).replacement
