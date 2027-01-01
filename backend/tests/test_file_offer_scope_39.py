"""Tool 41–45, 49 boundaries at the model offer and the real dispatch gate."""
from unittest.mock import AsyncMock

import pytest

from services.tools import ToolCall, ToolExecutionService, build_legacy_catalog
from tests.test_catalog_usage_24 import lookup
from tests.test_file_target_execution import fixture
from tests.test_tool_policy import context


def test_location_examples_and_unknown_field_correction():
    page = lookup(build_legacy_catalog(), "file_search")
    assert page["example_status"] == "verified"
    assert "只列一层" in page["description"] and "递归" in page["description"]
    assert "/" in page["path"]["examples"]["valid"]["path"]
    correction = page["query_correction"]["examples"]
    assert correction["invalid"]["arguments"]["query"] == correction["valid"]["keyword"]
    assert correction["invalid"]["submission_state"] == "not_dispatched"


async def test_one_level_and_recursive_search(fixture):
    executor, _, create = fixture
    create("报表/子目录/销售明细.csv")
    args = {"scope": "workspace", "path": "报表"}
    directory = await executor.execute("file_search", args)
    assert "子目录" in directory.summary and "销售明细.csv" not in directory.summary
    search = await executor.execute("file_search", dict(args, keyword="销售明细"))
    assert "报表/子目录/销售明细.csv" in search.summary


@pytest.mark.parametrize("keyword", [False, True])
@pytest.mark.parametrize("limit", [1, 2])
async def test_listing_does_not_report_a_truncated_count_as_total(fixture, monkeypatch, keyword, limit):
    executor, _, create = fixture
    create("报表/销售1.csv")
    create("报表/销售2.csv")
    cap = "_MAX_SEARCH_RESULTS" if keyword else "_MAX_LIST_ENTRIES"
    monkeypatch.setattr("services.file_executor." + cap, limit)
    args = {"scope": "workspace", "path": "报表"}
    if keyword:
        args["keyword"] = "销售"
    result = await executor.execute("file_search", args)
    title = result.summary.splitlines()[0]
    assert result.metadata["truncated"] is (limit == 1)
    if limit == 1:
        assert "仅显示 1 项" in title and "结果不完整" in title and "共" not in title
    else:
        assert "共 2 项" in title


@pytest.mark.parametrize("limit", ["partial_read", "read"])
async def test_restricted_turn_never_starts_full_table_or_general_kernel(limit):
    dispatcher = AsyncMock()
    before = AsyncMock()
    service = ToolExecutionService(build_legacy_catalog(), dispatcher)
    calls = [ToolCall("sheet", "code_execute", {"code": "print(pd.read_csv('orders.csv'))", "description": "读取整表"})]
    for key, code in [
        ("sum", "print(1 + 2)"),
        ("explicit", "emit_file('下载/合计.csv')"),
        ("auto", "open('下载/合计.csv','w').write('3')"),
    ]:
        calls.append(ToolCall(key, "code_execute", {"code": code, "description": key}))
    for call in calls:
        assert service.policy.decide(call.name, context(), call.arguments).outcome == "allow"
        result = await service.execute(call, context(action_limit=limit), before_dispatch=before)
        assert result.error.kind == "REQUEST_ACTION_RESTRICTED"
    before.assert_not_called()
    dispatcher.dispatch.assert_not_called()
