"""file_analysis_service 阶段边界测试。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree

import pandas as pd
import pytest

from services.agent.agent_result import AgentResult
from services.agent.file_analysis_service import (
    _build_analysis_result,
    _convert_to_parquet,
    _register_source,
    _resolve_analysis_path,
    _sandbox_parquet_path,
    _validate_analysis_file,
    analyze_file,
)
from services.agent.file_meta import FileMeta
from tests.test_file_target_execution import fixture


def _owner() -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id="conv-1",
        org_id="org-1",
        workspace_user_id="workspace-1",
        _ANALYZE_EXTENSIONS={".xlsx", ".xls", ".csv", ".tsv"},
    )


@pytest.mark.asyncio
async def test_analyze_file_success_orchestrates_stages(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    expected = AgentResult(summary="ok", status="success")
    cache = MagicMock(_staging_dir=None)
    cache.resolve.return_value = None
    executor = SimpleNamespace(
        workspace_root=str(tmp_path),
        resolve_safe_path=lambda _path: source,
    )
    settings = SimpleNamespace(file_workspace_root=str(tmp_path))

    with patch(
        "services.agent.file_path_cache.get_file_cache",
        return_value=cache,
    ), patch(
        "services.agent.file_analysis_service._convert_to_parquet",
        new=AsyncMock(return_value=(str(tmp_path / "sales.parquet"), None)),
    ), patch(
        "services.agent.file_analysis_service._build_analysis_result",
        return_value=expected,
    ):
        result = await analyze_file(
            _owner(), executor, {"path": str(source)}, settings,
        )

    assert result is expected
    cache.set_staging_dir.assert_called_once()


def test_invalid_file_id_is_retryable():
    result = _resolve_analysis_path(
        _owner(),
        MagicMock(),
        {"file_id": "bad-id"},
        MagicMock(),
    )
    assert isinstance(result, AgentResult)
    assert result.metadata["retryable"] is True
    assert "格式错误" in result.summary


def test_legacy_permission_error_is_not_retryable():
    cache = MagicMock()
    cache.resolve.return_value = None
    executor = MagicMock()
    executor.resolve_safe_path.side_effect = PermissionError("denied")

    result = _resolve_analysis_path(
        _owner(), executor, {"path": "../secret.csv"}, cache,
    )

    assert isinstance(result, AgentResult)
    assert result.metadata["retryable"] is False
    assert "路径不允许" in result.summary


def test_unsupported_extension_is_not_retryable(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("text", encoding="utf-8")

    result = _validate_analysis_file(
        str(source), "notes.txt", {".csv"},
    )

    assert result is not None
    assert result.metadata["retryable"] is False
    assert "仅支持" in result.summary


def test_missing_path_is_retryable():
    result = _resolve_analysis_path(
        _owner(), MagicMock(), {}, MagicMock(),
    )
    assert isinstance(result, AgentResult)
    assert result.metadata["retryable"] is True


def test_not_a_file_is_retryable(tmp_path):
    result = _validate_analysis_file(
        str(tmp_path / "missing.csv"), "missing.csv", {".csv"},
    )
    assert result is not None
    assert result.metadata["retryable"] is True


@pytest.mark.asyncio
async def test_conversion_timeout_registers_source(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    cache = MagicMock()

    with patch(
        "services.agent.data_query_cache.ensure_parquet_cache_csv",
        new=AsyncMock(side_effect=TimeoutError),
    ), patch(
        "services.agent.data_query_cache._ENSURE_CACHE_TIMEOUT",
        0.01,
    ):
        result = await _convert_to_parquet(
            SimpleNamespace(workspace_root=str(tmp_path)),
            cache,
            str(source),
            str(tmp_path),
        )

    assert isinstance(result, AgentResult)
    assert result.metadata["error_category"] == "timeout"
    assert result.metadata["public_error_code"] == "TOOL_TIMEOUT"
    assert source.name not in result.summary and "未取得分析结果" in result.summary
    assert result.metadata["retryable"] is True
    cache.register.assert_called()


@pytest.mark.asyncio
async def test_conversion_value_error_is_not_retryable(tmp_path):
    source = tmp_path / "empty.csv"
    source.write_text("", encoding="utf-8")

    with patch(
        "services.agent.data_query_cache.ensure_parquet_cache_csv",
        new=AsyncMock(side_effect=ValueError("空文件")),
    ):
        result = await _convert_to_parquet(
            SimpleNamespace(workspace_root=str(tmp_path)),
            MagicMock(),
            str(source),
            str(tmp_path),
        )

    assert isinstance(result, AgentResult)
    assert result.metadata["retryable"] is False
    assert result.summary == "空文件"


@pytest.mark.asyncio
async def test_csv_conversion_success(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    expected = (str(tmp_path / "sales.parquet"), None)

    with patch(
        "services.agent.data_query_cache.ensure_parquet_cache_csv",
        new=AsyncMock(return_value=expected),
    ):
        result = await _convert_to_parquet(
            SimpleNamespace(workspace_root=str(tmp_path)),
            MagicMock(),
            str(source),
            str(tmp_path),
        )

    assert result == expected


def test_build_result_registers_parquet_and_sheets(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    parquet = tmp_path / "sales.parquet"
    parquet.write_bytes(b"parquet")
    cache = MagicMock()
    executor = SimpleNamespace(workspace_root=str(tmp_path))
    meta = FileMeta(
        source_file=str(source),
        summary={"row_count": 1, "col_count": 2, "sheet_count": 2},
    )

    with patch(
        "services.agent.file_meta.read_file_meta",
        return_value=meta,
    ):
        result = _build_analysis_result(
            executor,
            cache,
            str(source),
            str(parquet),
            str(tmp_path),
            ["一月", "二月"],
            0.2,
        )

    assert result.status == "success"
    assert "Sheet 列表" in result.summary
    cache.set_parquet.assert_called_once_with(str(source), str(parquet))
    cache.set_analyzed.assert_called_once_with(str(source), True)


def test_build_result_rejects_missing_metadata(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    staging = tmp_path / "staging" / "conv-1"
    staging.mkdir(parents=True)
    parquet = staging / "cache.parquet"
    parquet.write_bytes(b"parquet")
    cache = MagicMock()

    with patch(
        "services.agent.file_meta.read_file_meta",
        return_value=None,
    ):
        result = _build_analysis_result(
            SimpleNamespace(workspace_root=str(tmp_path)),
            cache,
            str(source),
            str(parquet),
            str(staging),
            None,
            0.1,
        )

    assert result.status == "error"
    assert result.error_message == "PARQUET_METADATA_MISSING"
    assert result.metadata["retryable"] is True
    cache.set_parquet.assert_not_called()
    cache.set_analyzed.assert_not_called()


def test_build_result_renders_real_parquet_path_for_simplified_csv_meta(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    staging = tmp_path / "staging" / "conv-1"
    staging.mkdir(parents=True)
    parquet = staging / "_cache_v3.0_real_csv.parquet"
    parquet.write_bytes(b"parquet")
    meta = FileMeta(
        source_file=str(source),
        summary={"row_count": 1, "col_count": 2, "sheet_count": 1},
    )

    with patch(
        "services.agent.file_meta.read_file_meta",
        return_value=meta,
    ):
        result = _build_analysis_result(
            SimpleNamespace(workspace_root=str(tmp_path)),
            MagicMock(),
            str(source),
            str(parquet),
            str(staging),
            None,
            0.1,
        )

    expected = "staging/_cache_v3.0_real_csv.parquet"
    assert result.status == "success"
    assert f"<parquet_path>{expected}</parquet_path>" in result.summary
    assert expected in result.summary


def test_build_result_replaces_stale_cached_xml_path(tmp_path):
    source = tmp_path / "report.xlsx"
    source.write_bytes(b"xlsx")
    staging = tmp_path / "staging" / "conv-1"
    staging.mkdir(parents=True)
    parquet = staging / "_cache_v3.0_actual_sheet0.parquet"
    parquet.write_bytes(b"parquet")
    meta = FileMeta(
        source_file=str(source),
        summary={"row_count": 1, "col_count": 1, "sheet_count": 1},
        xml_view="<parquet_path>staging/guessed.parquet</parquet_path>",
    )

    with patch(
        "services.agent.file_meta.read_file_meta",
        return_value=meta,
    ):
        result = _build_analysis_result(
            SimpleNamespace(workspace_root=str(tmp_path)),
            MagicMock(),
            str(source),
            str(parquet),
            str(staging),
            None,
            0.1,
        )

    assert "staging/_cache_v3.0_actual_sheet0.parquet" in result.summary
    assert "staging/guessed.parquet" not in result.summary


def test_build_result_rejects_parquet_outside_current_staging(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("month,sales\n1,10\n", encoding="utf-8")
    staging = tmp_path / "staging" / "conv-1"
    staging.mkdir(parents=True)
    parquet = tmp_path / "other" / "cache.parquet"
    parquet.parent.mkdir()
    parquet.write_bytes(b"parquet")
    cache = MagicMock()

    result = _build_analysis_result(
        SimpleNamespace(workspace_root=str(tmp_path)),
        cache,
        str(source),
        str(parquet),
        str(staging),
        None,
        0.1,
    )

    assert result.status == "error"
    assert result.metadata["retryable"] is True
    cache.set_parquet.assert_not_called()
    cache.set_analyzed.assert_not_called()


def test_sandbox_parquet_path_requires_existing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        _sandbox_parquet_path(
            str(tmp_path / "staging" / "missing.parquet"),
            str(tmp_path / "staging"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "separator"),
    [(".csv", ","), (".tsv", "\t")],
)
async def test_real_delimited_conversion_returns_executable_stable_path(
    tmp_path, suffix, separator,
):
    from services.agent.data_query_cache import ensure_parquet_cache_csv

    source = tmp_path / f"sales{suffix}"
    source.write_text(
        f"month{separator}sales\n1{separator}10\n",
        encoding="utf-8",
    )
    staging = tmp_path / "staging" / "conv-1"
    staging.mkdir(parents=True)
    executor = SimpleNamespace(workspace_root=str(tmp_path))

    first_cache_path, _ = await ensure_parquet_cache_csv(
        str(source), str(staging),
    )
    first_result = _build_analysis_result(
        executor,
        MagicMock(),
        str(source),
        first_cache_path,
        str(staging),
        None,
        0.1,
    )
    second_cache_path, _ = await ensure_parquet_cache_csv(
        str(source), str(staging),
    )
    second_result = _build_analysis_result(
        executor,
        MagicMock(),
        str(source),
        second_cache_path,
        str(staging),
        None,
        0.1,
    )

    first_xml = ElementTree.fromstring(first_result.summary)
    second_xml = ElementTree.fromstring(second_result.summary)
    first_path = first_xml.findtext("./data_access/parquet_path")
    second_path = second_xml.findtext("./data_access/parquet_path")
    assert first_path == second_path
    assert first_path == f"staging/{Path(first_cache_path).name}"
    sandbox_file = tmp_path / "staging" / "conv-1" / Path(first_path).name
    frame = pd.read_parquet(sandbox_file)
    assert frame.to_dict(orient="records") == [{"month": 1, "sales": 10}]


def test_register_source_ignores_external_relative_path(tmp_path):
    external = tmp_path.parent / "external.csv"
    cache = MagicMock()
    _register_source(
        SimpleNamespace(workspace_root=str(tmp_path)),
        cache,
        str(external),
    )
    cache.register.assert_called_once_with(
        "external.csv", workspace=str(external),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["excluded", "failed", "merged", "partial", "aggregate_only"])
async def test_workbook_receipt_tracks_converted_sheets_and_replays_without_io(
    fixture, monkeypatch, tmp_path, case,
):
    """Only the sheet-role model and selected read failures are simulated."""
    from services.agent.file_ai_decision import AIDecision, SheetDecision
    from services.agent.file_path_cache import get_file_cache
    from services.agent.owned_excel_reader import ExcelReaderLease
    from services.agent.tool_result_cache import reusable_result
    from services.file_resources import workspace_view
    from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
    from services.tools import ToolCall
    from services.tools.file_calls import resolve_file_call
    from services.tools.result_payload import ToolPayloadError, encode_result

    executor, _, create = fixture
    path = "uploads/private.xlsx"
    source = create(path)
    outcomes = {"汇总页": "aggregated", "说明页": "meta", "其他页": "skip"}
    if case == "excluded":
        del outcomes["汇总页"]
    with pd.ExcelWriter(source, engine="openpyxl") as writer:
        for name, rows in zip(outcomes, [6, 10, 13]):
            pd.DataFrame({"id": range(rows)}).to_excel(writer, sheet_name=name, index=False)
        if case in {"merged", "partial"}:
            outcomes['明细"&'] = "data"
            pd.DataFrame({
                "month": [1, 1, 2], "product": ["A", "B", "A"], "amount": [10, 20, 30],
            }).to_excel(writer, sheet_name='明细"&', index=False)
            outcomes["模板"] = "data"
            pd.DataFrame(columns=["id"]).to_excel(writer, sheet_name="模板", index=False)
        if case in {"failed", "partial"}:
            outcomes["故障页"] = "data"
            pd.DataFrame({"id": [1]}).to_excel(writer, sheet_name="故障页", index=False)

    def load_sheet(reader, name, *args, **kwargs):
        if name == "故障页":
            raise OSError("private reader details")
        return reader._reader.load_sheet(name, *args, **kwargs)

    monkeypatch.setattr(ExcelReaderLease, "load_sheet", load_sheet, raising=False)
    judge = AsyncMock(return_value=AIDecision(
        header_row=1, data_start_row=2,
        sheets=[SheetDecision(name, role) for name, role in outcomes.items()],
    ))
    monkeypatch.setattr("services.agent.file_ai_judge.adjudicate", judge)
    runtime = executor.tool_runtime
    args = {"path": path, "scope": "workspace"}
    result = await runtime.execute("file_analyze", args, call_id="book")
    judge.assert_awaited_once()
    cache = get_file_cache(executor.conversation_id)
    if case in {"excluded", "failed"}:
        assert result.status == "error" and result.error.retryable is False
        assert result.recovery_code == "TOOL_EXECUTION_FAILED" and result.outcome == "failed"
        assert "无可合并明细" in result.raw.summary and "说明表" in result.raw.summary
        assert ("读取或处理失败" in result.raw.summary) == (case == "failed")
        assert not any(x in result.raw.summary for x in ["为空", "private", *outcomes])
        assert not cache.is_analyzed(str(source)) and cache.resolve(str(source)) is None
        assert not list(tmp_path.rglob("*.parquet")) and not list(tmp_path.rglob("*.snapshot"))
    elif case == "aggregate_only":
        assert result.status == "success"
        xml = ElementTree.fromstring(result.raw.summary)
        assert "仅含汇总表" in xml.findtext("./sheet_results/scope")
        data = pd.read_parquet(cache.resolve(str(source)))
        assert data["_sheet"].unique().tolist() == ["汇总页"]
        assert data.id.tolist() == list(range(6))
    else:
        assert result.status == ("partial" if case == "partial" else "success")
        xml = ElementTree.fromstring(result.raw.summary)
        labels = {e.get("name"): e.text for e in xml.findall("./sheet_results/sheet")}
        assert labels['明细"&'] == "已并入数据行" and labels["模板"] == "仅表头"
        assert labels["汇总页"] == "按分类排除" and "private reader details" not in result.raw.summary
        if case == "partial":
            assert labels["故障页"] == "读取或处理失败"
            assert result.business_facts()["coverage"] == "partial" and not reusable_result(result)
        data = pd.read_parquet(cache.resolve(str(source)))
        assert data["_sheet"].unique().tolist() == ['明细"&']
        assert data.amount.sum() == 60
        assert data.groupby("month").amount.sum().to_dict() == {1: 30, 2: 30}
        assert data.groupby("product").amount.sum().to_dict() == {"A": 40, "B": 20}
        again = await runtime.execute("file_analyze", args, call_id="same")
        assert again.status == result.status and again.raw.summary == result.raw.summary

    context = runtime.context()
    with patch("services.agent.data_query_cache.ensure_parquet_cache") as convert:
        # Runtime binds the resolved target before recording or recovering an operation.
        payload = encode_result(result)
        with pytest.raises(ToolPayloadError, match="tool_payload_origin_mismatch"):
            ActorToolLifecycle._replayed(payload, ToolCall("book", "file_analyze", args), context, result.decision)
        prepared = resolve_file_call(executor, "file_analyze", args)
        restored = ActorToolLifecycle._replayed(
            payload, ToolCall("book", "file_analyze", prepared.arguments), context, result.decision,
        )
        assert restored.execution.replayed and not restored.execution.handler_started
        assert restored.model_content("chat") == result.model_content("chat")
        assert restored.business_facts()["coverage"] == result.business_facts()["coverage"]
        missing = await runtime.execute(
            "file_analyze", args, call_id="missing",
            lifecycle=ActorToolLifecycle(SimpleNamespace(), context, recovery_only=True),
        )
        assert "ACTOR_RECOVERY_UNRECORDED_EFFECT" in str(missing.exception)
        assert not missing.execution.handler_started
        convert.assert_not_called()
    judge.assert_awaited_once()
    if not result.is_failure:
        assert workspace_view(context, restored.workspace_sources).replacement is None
        source.write_text("replacement")
        assert workspace_view(context, restored.workspace_sources).replacement is not None


def test_legacy_sheet_candidates_are_not_evidence_of_merged_rows():
    from services.agent.file_xml_renderer import render_xml
    meta = FileMeta(evidence_summary={"sheets": {"merged": ["unknown"], "skipped": []}})
    xml = ElementTree.fromstring(render_xml(meta, "staging/test.parquet"))
    assert "未记录实际合并范围" in xml.findtext("sheet_results")
    assert not xml.findall("./sheet_results/sheet")


def _assert_private_diagnostic_absent(result):
    assert result.status == "error"
    for view in (result.summary, result.error_message, result.metadata,
                 result.to_message_content(), result.to_tool_content()):
        assert "private-sentinel" not in str(view)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["value", "reader", "structured"])
async def test_analysis_diagnostics_are_not_public(tmp_path, failure):
    from services.agent.file_ai_judge import AnalyzeAttemptLog, FileAnalyzeError

    source = tmp_path / "report.csv"
    source.write_text("quantity\n3\n")
    diagnostic = "/private-sentinel/source.csv\nprivate-sentinel"
    error = {
        "value": ValueError(diagnostic),
        "reader": RuntimeError(diagnostic),
        "structured": FileAnalyzeError(
            "rate_limit", diagnostic, True, "retry_after_delay", retry_delay_seconds=5,
            file_name=diagnostic, user_message=diagnostic, path_type=diagnostic,
            file_size_mb=1.5, total_rows=120,
            attempts=[
                AnalyzeAttemptLog(1, diagnostic, "default", elapsed_ms=48,
                                  error_category="rate_limit", error_message=diagnostic),
                AnalyzeAttemptLog(2, diagnostic, "default", elapsed_ms=65,
                                  error_category=diagnostic, error_message=diagnostic),
            ],
        ),
    }[failure]
    with patch("services.agent.data_query_cache.ensure_parquet_cache_csv",
               new=AsyncMock(side_effect=error)):
        result = await _convert_to_parquet(
            SimpleNamespace(workspace_root=str(tmp_path)), MagicMock(), str(source), str(tmp_path),
        )
    _assert_private_diagnostic_absent(result)
    if failure == "structured":
        assert result.metadata["retryable"] is True
        assert result.metadata["suggested_action"] == "retry_after_delay"
        assert result.metadata["retry_delay_seconds"] == 5
        assert result.metadata["error_category"] == "rate_limit"
        assert result.metadata["file_context"] == {"size_mb": 1.5, "rows": 120}
        assert result.metadata["attempts_summary"] == [
            {"n": 1, "elapsed_ms": 48, "category": "rate_limit"},
            {"n": 2, "elapsed_ms": 65},
        ]
    else:
        assert result.metadata["retryable"] is False


def test_analysis_path_failure_is_private(tmp_path):
    executor = MagicMock(workspace_root=str(tmp_path))
    executor.resolve_safe_path.side_effect = PermissionError("/private-sentinel/report.csv")
    result = _resolve_analysis_path(_owner(), executor, {"path": "folder/report.csv"}, MagicMock())
    _assert_private_diagnostic_absent(result)
    assert "路径不允许" in result.summary
    _assert_private_diagnostic_absent(_validate_analysis_file(
        "/private-sentinel/report.csv", "report.csv", {".csv"},
    ))


@pytest.mark.asyncio
async def test_analysis_result_build_failure_is_private(tmp_path):
    source = tmp_path / "report.csv"
    source.write_text("quantity\n3\n")
    executor = SimpleNamespace(workspace_root=str(tmp_path), resolve_safe_path=lambda _: source)
    with patch("services.agent.file_path_cache.get_file_cache", return_value=MagicMock()), patch(
        "services.agent.file_analysis_service._convert_to_parquet",
        new=AsyncMock(return_value=("report.parquet", None)),
    ), patch(
        "services.agent.file_analysis_service._build_analysis_result",
        side_effect=RuntimeError("/private-sentinel/report.parquet"),
    ) as build:
        result = await analyze_file(
            _owner(), executor, {"path": str(source)}, SimpleNamespace(file_workspace_root=str(tmp_path)),
        )
    build.assert_called_once()
    _assert_private_diagnostic_absent(result)


@pytest.mark.asyncio
async def test_analysis_control_flow_is_not_a_conversion_failure(tmp_path):
    import asyncio
    from services.conversation_state import ConversationPauseRequested
    from services.tools.feedback import BudgetExhausted

    source = tmp_path / "report.csv"
    source.write_text("quantity\n3\n")
    for control in (BudgetExhausted, ConversationPauseRequested, asyncio.CancelledError):
        with patch("services.agent.data_query_cache.ensure_parquet_cache_csv",
                   new=AsyncMock(side_effect=control)), pytest.raises(control):
            await _convert_to_parquet(
                SimpleNamespace(workspace_root=str(tmp_path)), MagicMock(), str(source), str(tmp_path),
            )


async def test_timeout_reaches_model_without_internal_diagnostics(fixture, monkeypatch):
    executor, _, create = fixture
    create("report.csv")
    convert = AsyncMock(side_effect=TimeoutError("/private-sentinel/secret.csv"))
    monkeypatch.setattr("services.agent.data_query_cache.ensure_parquet_cache_csv", convert)
    result = await executor.tool_runtime.execute(
        "file_analyze", {"scope": "workspace", "path": "report.csv"}, call_id="timeout")
    convert.assert_awaited_once()
    assert result.recovery_code == "TOOL_TIMEOUT"
    text = "\n".join(part["text"] for part in result.model_content("chat"))
    assert "超时" in text and "TOOL_TIMEOUT outcome=failed" in text
    _assert_private_diagnostic_absent(result.raw)


async def test_restricted_conversion_cannot_inherit_another_tasks_decision_or_failure(fixture, monkeypatch):
    from services.agent.file_ai_decision import AIDecision
    from services.agent.file_ai_judge import FileAnalyzeError
    from services.agent.file_path_cache import get_file_cache
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    owner, files, create = fixture
    owner.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("read", "list"), paths=("a.xlsx", "b.xlsx")),), "test", True)
    for path, value in (("a.xlsx", 42), ("b.xlsx", 72)):
        pd.DataFrame({"month": [1, 2], "amount": [value, 100]}).to_excel(create(path), index=False)
    judge = AsyncMock(side_effect=[
        FileAnalyzeError("timeout", "private-sentinel", True, "retry_immediately"),
        AIDecision(header_row=1, data_start_row=2), AIDecision(header_row=1, data_start_row=2),
    ])
    monkeypatch.setattr("services.agent.file_ai_judge.adjudicate", judge)

    async def run(name):
        return await analyze_file(owner, files, {"path": name, "scope": "workspace"}, None)

    owner.task_id = "first"
    _assert_private_diagnostic_absent(await run("a.xlsx"))
    assert (await run("a.xlsx")).status == "error"
    judge.assert_awaited_once()
    owner.task_id = "next"
    for name in ("a.xlsx", "b.xlsx"):
        result = await run(name)
        assert result.status == "success"
        xml = ElementTree.fromstring(result.summary)
        assert xml.find("data_access").get("ready") == "false"
        assert "staging/" not in result.summary and "read_parquet" not in result.summary
        assert result.metadata["workspace_sources"]["read"]
        assert result.metadata["isolated_file_analysis"] is True
        assert get_file_cache(owner.conversation_id).attachment_parquet(name) is None
    assert judge.await_count == 3


@pytest.mark.parametrize("change", ["revoke", "replace"])
async def test_conversion_rechecks_input_before_returning_rows(fixture, monkeypatch, change):
    from services.agent import data_query_cache
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    owner, files, create = fixture
    owner.resource_access_boundary = ResourceAccessBoundary(
        (ResourceRule(("read", "list"), paths=("a.csv",)),), "test", True)
    source = create("a.csv")
    source.write_text("name,value\nprivate-sentinel,5\n")
    original = data_query_cache.ensure_parquet_cache_csv
    converted = []

    async def convert(*args):
        cache, names = await original(*args)
        converted.append(Path(cache))
        if change == "revoke":
            owner.resource_access_boundary = ResourceAccessBoundary()
        else:
            source.write_text("new version")
        return cache, names

    monkeypatch.setattr(data_query_cache, "ensure_parquet_cache_csv", convert)
    result = await analyze_file(owner, files, {"path": "a.csv", "scope": "workspace"}, None)
    _assert_private_diagnostic_absent(result)
    assert result.error_message == "RESOURCE_CHANGED"
    assert len(converted) == 1 and not converted[0].parent.exists()


def test_limited_read_grant_does_not_project_an_old_attachment_cache(monkeypatch):
    from services.handlers.chat_context.attachments import bind_derivatives, project_derivatives
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    xml = "<attachments>  <file><path>a.csv</path><status>raw</status></file></attachments>"
    proof = ("staging/shared.parquet", "proof")
    message = {"content": xml}
    bind_derivatives(message, xml, {"a.csv": proof})
    cache = MagicMock()
    cache.attachment_parquet.return_value = proof
    monkeypatch.setattr("services.agent.file_path_cache.get_file_cache", lambda _: cache)
    for dirs in [(), (".",)]:
        access = ResourceAccessBoundary((ResourceRule(("read",), paths=("a.csv",), directories=dirs),), "test", True)
        wire = [message]
        project_derivatives(wire, SimpleNamespace(resource_access=access.as_dict()), "conv")
        assert ("staging/shared.parquet" in wire[0]["content"]) == bool(dirs)
    cache.attachment_parquet.assert_called_once_with("a.csv")
