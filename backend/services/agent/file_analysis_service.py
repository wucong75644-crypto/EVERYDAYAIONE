"""file_analyze 的路径解析、格式转换与结果登记。"""

from __future__ import annotations

import asyncio
import math
import os
import time
from pathlib import Path
from typing import Any

from loguru import logger

from services.agent.agent_result import AgentResult
from services.agent.original_file_analysis import (
    ORIGINAL_MAX_BYTES as ORIGINAL_MAX_BYTES,
    ORIGINAL_SUFFIXES as ORIGINAL_SUFFIXES,
    analyze_original as analyze_original,
    read_original as read_original,
)


async def analyze_file(
    owner: Any,
    executor: Any,
    args: dict[str, Any],
    settings: Any,
) -> AgentResult:
    """在文件分析边界收口未分类异常，避免上层把内部诊断当成工具回执。"""
    from services.conversation_state import ConversationPauseRequested
    from services.file_resources import FileTargetError
    from services.tools.feedback import BudgetExhausted, LeaseExpired
    from services.tools.resource_access import ResourceAccessError

    try:
        return await _analyze_file(owner, executor, args, settings)
    except (ConversationPauseRequested, BudgetExhausted, LeaseExpired, FileTargetError, ResourceAccessError):
        raise
    except Exception as error:
        logger.warning("file_analyze failed | reason={}", type(error).__name__)
        return _error("文件分析未完成，请核对文件及已有结果。", "FILE_ANALYSIS_FAILED", False)


async def _analyze_file(owner, executor, args, settings) -> AgentResult:
    from core.workspace import resolve_staging_dir
    from services.agent.file_path_cache import get_file_cache

    cache = get_file_cache(owner.conversation_id)
    resolved = _resolve_analysis_path(owner, executor, args, cache)
    if isinstance(resolved, AgentResult):
        return resolved
    abs_path, display_path = resolved
    scope_error = _validate_resource_scope(
        owner, executor, args, abs_path, display_path,
    )
    if scope_error:
        return scope_error
    validation = _validate_analysis_file(
        abs_path, display_path, owner._ANALYZE_EXTENSIONS,
    )
    if validation:
        return validation
    from contextlib import nullcontext
    from tempfile import TemporaryDirectory
    from services.agent.file_path_cache import FilePathCache
    from services.file_resources import FileTargetResolver
    from services.tools.resource_access import resource_boundary

    resolver = FileTargetResolver(owner, executor)
    source = resolver.reference(Path(abs_path))
    access = resolver.access
    relative = str(Path(abs_path).relative_to(executor.workspace_root))
    access.require("read", relative)
    # A file grant authorizes this input, never another task's derived files,
    # schema decisions, related-file index or a mount of the shared directory.
    shared = access.can_read_workspace
    if shared:
        directory = nullcontext(resolve_staging_dir(
            settings.file_workspace_root, owner.workspace_user_id,
            getattr(owner, "org_id", None), owner.conversation_id,
        ))
    else:
        directory = TemporaryDirectory(prefix="file-analysis-")
        cache = FilePathCache()

    with directory as staging_dir:
        if not cache._staging_dir:
            cache.set_staging_dir(staging_dir)
        options = {}
        if not shared:
            from services.task_execution.reducer import digest
            options["failure_scope"] = digest([
                source, str(getattr(owner, "task_id", None) or staging_dir),
                owner.conversation_id, access.as_dict(),
            ])
        started_at = time.monotonic()
        converted = await _convert_to_parquet(
            executor, cache, abs_path, staging_dir, **options,
        )
        if isinstance(converted, AgentResult):
            return converted
        # Do not publish a converted file under a changed source or grant.
        if (resource_boundary(owner) != access or not access.permits("read", relative)
                or (args.get("scope") != "workspace"
                    and resolver.manifest != getattr(owner, "resource_manifest", None))
                or resolver.reference(Path(abs_path)) != source):
            return _error("读取期间授权或文件版本变化，未返回表格内容。请重新核对。", "RESOURCE_CHANGED", False)
        cache_path, sheet_names = converted
        result = _build_analysis_result(
            executor, cache, abs_path, cache_path, staging_dir, sheet_names,
            round(time.monotonic() - started_at, 2), expose_staging=shared,
        )
        if result.status in {"success", "partial"}:
            result.metadata["workspace_sources"] = {"read": [source]}
            if not shared:
                result.metadata["isolated_file_analysis"] = True
        return result


def _validate_resource_scope(
    owner: Any,
    executor: Any,
    args: dict[str, Any],
    abs_path: str,
    display_path: str,
) -> AgentResult | None:
    manifest = getattr(owner, "resource_manifest", None)
    if manifest is None or args.get("scope") == "workspace":
        return None
    try:
        relative = str(
            Path(abs_path).relative_to(Path(executor.workspace_root))
        )
    except ValueError:
        relative = ""
    if relative in manifest.allowed_paths:
        return None
    return _error(
        "文件不属于当前任务资源，请核对所选附件。",
        "RESOURCE_PATH_NOT_IN_MANIFEST",
        False,
    )


def _resolve_analysis_path(
    owner: Any,
    executor: Any,
    args: dict[str, Any],
    cache: Any,
) -> tuple[str, str] | AgentResult:
    from services.file_resources import FileTargetError, FileTargetResolver
    from services.tools.feedback import BudgetExhausted, LeaseExpired
    from services.tools.resource_access import ResourceAccessError
    from services.tools.file_calls import active_file_call, validate_selectors
    prepared = active_file_call("file_analyze")
    try:
        validate_selectors(args)
        if prepared is not None:
            target = prepared.targets[0]
        else:
            if args.get("scope") is not None:
                from services.tools.resource_access import ResourceSelections
                ResourceSelections().scope(owner, "file_analyze", args, executor)
            resolver = FileTargetResolver(owner, executor, scope=args.get("scope") or "current")
            selectors = [args.get("resource_ref"), args.get("file_id"), args.get("path")]
            targets = [resolver.resolve(value) for value in selectors if value]
            if not targets:
                return _error("请提供 resource_ref、file_id 或 path", "RESOURCE_TARGET_REQUIRED", True)
            if len({item.path for item in targets}) != 1:
                return _error("文件参数指向不同目标", "RESOURCE_SELECTOR_CONFLICT", False)
            target = targets[0]
        target.validate()
        return str(target.path), args.get("file_id") or args.get("path") or str(target.path.relative_to(Path(executor.workspace_root)))
    except (BudgetExhausted, LeaseExpired):
        raise
    except (FileTargetError, ResourceAccessError) as error:
        retryable = getattr(error, "code", "") in {
            "RESOURCE_NOT_FOUND", "RESOURCE_TARGET_REQUIRED", "RESOURCE_REFERENCE_INVALID", "RESOURCE_AMBIGUOUS",
        }
        summary = str(error)
        if error.code == "RESOURCE_NOT_FOUND":
            summary = "RESOURCE_NOT_FOUND: 未找到文件，请核对所选文件或引用。"
        if isinstance(error, ResourceAccessError):
            summary = f"路径不允许: {summary}"
        return _error(summary, error.code, retryable)
    except (ValueError, OSError):
        return _error("路径不允许或无法读取，请核对工作区相对路径和访问权限。", "FILE_PATH_UNAVAILABLE", False)


def _validate_analysis_file(
    abs_path: str,
    display_path: str,
    allowed_extensions: set[str],
) -> AgentResult | None:
    if not os.path.isfile(abs_path):
        return _error(
            "文件不存在或不是普通文件，请核对所选文件。",
            "RESOURCE_NOT_FILE",
            True,
        )
    extension = Path(abs_path).suffix.lower()
    if extension not in allowed_extensions:
        return _error(
            "file_analyze 仅支持 Excel/CSV/TSV 文件。",
            "UNSUPPORTED_FORMAT",
            False,
        )
    return None


async def _convert_to_parquet(
    executor: Any,
    cache: Any,
    abs_path: str,
    staging_dir: str,
    *, failure_scope: str | None = None,
) -> tuple[str, list[str] | None] | AgentResult:
    from services.agent.data_query_cache import (
        _ENSURE_CACHE_TIMEOUT,
        SheetMergeError,
        ensure_parquet_cache,
        ensure_parquet_cache_csv,
        validate_xlsx_safety,
    )
    from services.agent.file_ai_judge import FileAnalyzeError
    from services.conversation_state import ConversationPauseRequested
    from services.file_resources import FileTargetError
    from services.tools.feedback import BudgetExhausted, LeaseExpired
    from services.tools.resource_access import ResourceAccessError

    extension = Path(abs_path).suffix.lower()
    try:
        from services.file_resources import source_snapshot
        async with source_snapshot(abs_path, staging_dir) as snapshot:
            if extension in {".xlsx", ".xls"}:
                validate_xlsx_safety(snapshot)
            operation = (
                ensure_parquet_cache_csv(snapshot, staging_dir)
                if extension in {".csv", ".tsv"}
                else ensure_parquet_cache(snapshot, None, staging_dir, failure_scope=failure_scope)
            )
            converted = await asyncio.wait_for(operation, timeout=_ENSURE_CACHE_TIMEOUT)
        return converted
    except (ConversationPauseRequested, BudgetExhausted, LeaseExpired):
        raise
    except (FileTargetError, ResourceAccessError) as error:
        return _error(str(error), error.code, False)
    except asyncio.TimeoutError:
        _register_source(executor, cache, abs_path)
        result = _error(
            "表格分析超时，未取得分析结果。请先核对已有结果，再决定是否重试。",
            "TOOL_TIMEOUT",
            True,
        )
        result.metadata.update({
            "error_category": "timeout",
            "public_error_code": "TOOL_TIMEOUT",
            "submission_state": "failed",
        })
        return result
    except FileAnalyzeError as error:
        _register_source(executor, cache, abs_path)
        return _analysis_failure(error)
    except SheetMergeError as error:
        result = _error(str(error), str(error), False)
        result.metadata.update(public_error_code="TOOL_EXECUTION_FAILED", submission_state="failed")
        return result
    except ValueError as error:
        if error.args == ("空文件",) or error.args == (f"CSV 文件为空: {Path(abs_path).name}",):
            return _error("空文件", "FILE_EMPTY", False)
        return _error("无法解析表格，请检查文件格式、表头和数据内容。", "FILE_FORMAT_INVALID", False)
    except Exception:
        return _error("文件解析失败，请检查文件能否正常打开。", "FILE_CONVERSION_FAILED", False)


def _analysis_failure(error) -> AgentResult:
    """仅投影公开分类和恢复信息，避免诊断、源路径和历次尝试内容进入回执。"""
    messages = {
        "file_too_large": "文件超出处理上限，请提供较小的文件。",
        "file_too_complex": "表格结构复杂，请检查表头和数据区域。",
        "file_corrupted": "文件无法读取，请检查格式或重新上传。",
        "unsupported_format": "仅支持 Excel、CSV 和 TSV 文件。",
        "timeout": "分析服务响应超时，未取得分析结果。",
        "network_failure": "分析服务连接失败，未取得分析结果。",
        "rate_limit": "分析服务繁忙，未取得分析结果。",
        "api_unavailable": "分析服务暂时不可用。",
        "llm_output_invalid": "未获得可用的表格结构。",
        "auth_failure": "分析服务鉴权失败，请联系管理员。",
        "internal_error": "文件分析失败，请核对已有结果或联系管理员。",
    }
    category = error.error_category if error.error_category in messages else "internal_error"
    result = _error(messages[category], category, error.retryable is True)
    result.metadata["error_category"] = category
    if category == "timeout":
        result.metadata.update(public_error_code="TOOL_TIMEOUT", submission_state="failed")
    if error.suggested_action in ("ask_user", "escalate", "retry_after_delay", "retry_immediately"):
        result.metadata["suggested_action"] = error.suggested_action
    if type(error.retry_delay_seconds) is int:
        result.metadata["retry_delay_seconds"] = error.retry_delay_seconds
    # 保留规模和尝试次数，不带文件名、内部模型、原始诊断或堆栈。
    facts = error.to_metadata()
    result.metadata["file_context"] = {
        key: value for key, value in facts["file_context"].items()
        if key in {"size_mb", "rows"} and (
            type(value) is int or (type(value) is float and math.isfinite(value))
        )
    }
    result.metadata["attempts_summary"] = [
        {key: value for key, value in attempt.items()
         if (key in {"n", "elapsed_ms"} and type(value) is int)
         or (key == "category" and isinstance(value, str) and value in messages)}
        for attempt in facts["attempts_summary"]
    ]
    return result


def _build_analysis_result(
    executor: Any,
    cache: Any,
    abs_path: str,
    cache_path: str,
    staging_dir: str,
    sheet_names: list[str] | None,
    elapsed: float,
    *, expose_staging: bool = True,
) -> AgentResult:
    from services.agent.file_meta import read_file_meta
    from services.agent.file_xml_renderer import render_xml

    try:
        parquet_path = _sandbox_parquet_path(cache_path, staging_dir)
    except (FileNotFoundError, ValueError) as error:
        logger.error(
            f"file_analyze parquet contract invalid | "
            f"file={Path(abs_path).name} | reason={error}"
        )
        return _error(
            "文件转换完成，但 Parquet 访问路径无效，请重新分析。",
            f"PARQUET_PATH_CONTRACT_INVALID:{type(error).__name__}",
            True,
        )
    meta = read_file_meta(cache_path)
    if meta is None:
        logger.error(
            f"file_analyze metadata missing | file={Path(abs_path).name}"
        )
        return _error(
            "文件转换完成，但分析元数据缺失，请重新分析。",
            "PARQUET_METADATA_MISSING",
            True,
        )
    # Cached content can be shared by different sources. Bind provenance only
    # in this call's view; never rewrite shared metadata outside its cache lock.
    meta.source_file = abs_path
    file_view = render_xml(
        meta,
        parquet_path=parquet_path if expose_staging else None,
        original_path=_sandbox_original_path(abs_path, executor.workspace_root),
        related_files=meta.related_files if expose_staging else None,
    )
    name = Path(abs_path).name
    _register_source(executor, cache, abs_path)
    cache.set_parquet(abs_path, cache_path)
    cache.set_analyzed(abs_path, True)
    lines = [file_view]
    sheets = (meta.evidence_summary or {}).get("sheets") or {}
    if not sheets and sheet_names and len(sheet_names) > 1:
        lines.extend(["", f"Sheet 列表: {', '.join(sheet_names)}"])
    _log_analysis_success(name, meta, elapsed)
    return AgentResult(summary="\n".join(lines), status="partial" if sheets.get("failed") else "success")


def _sandbox_parquet_path(cache_path: str, staging_dir: str) -> str:
    """把真实缓存路径投影为 code_execute 可直接读取的 staging 相对路径。"""
    resolved_cache = Path(cache_path).resolve()
    if not resolved_cache.is_file():
        raise FileNotFoundError("converted parquet does not exist")
    resolved_staging = Path(staging_dir).resolve()
    try:
        relative = resolved_cache.relative_to(resolved_staging)
    except ValueError as error:
        raise ValueError("converted parquet is outside staging") from error
    return (Path("staging") / relative).as_posix()


def _sandbox_original_path(abs_path: str, workspace_root: str) -> str:
    """返回沙盒视角的原文件路径；外部资源仅暴露文件名。"""
    try:
        return Path(abs_path).resolve().relative_to(
            Path(workspace_root).resolve()
        ).as_posix()
    except ValueError:
        return Path(abs_path).name


def _register_source(
    executor: Any,
    cache: Any,
    abs_path: str,
) -> None:
    name = Path(abs_path).name
    cache.register(name, workspace=abs_path)
    try:
        relative = str(
            Path(abs_path).relative_to(Path(executor.workspace_root))
        )
        cache.register(relative, workspace=abs_path)
    except ValueError:
        pass


def _log_analysis_success(name: str, meta: Any, elapsed: float) -> None:
    ai = (meta.ai_decision if meta else None) or {}
    path_type = (
        meta.schema.get("path_type")
        if meta and meta.schema else None
    ) or "?"
    logger.info(
        f"file_analyze OK | {name} | "
        f"{meta.summary.get('row_count', '?') if meta else '?'}×"
        f"{meta.summary.get('col_count', '?') if meta else '?'} | "
        f"path={path_type} | model={ai.get('model_used', '?')} | "
        f"ai_attempts={ai.get('attempt_count', '?')} | "
        f"ai_ms={ai.get('elapsed_ms', '?')} | total={elapsed}s"
    )


def _error(
    summary: str,
    error_message: str,
    retryable: bool,
) -> AgentResult:
    return AgentResult(
        summary=summary,
        status="error",
        error_message=error_message,
        metadata={"retryable": retryable},
    )
