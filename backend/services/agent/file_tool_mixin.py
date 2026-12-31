"""
文件操作 + 社交爬虫工具 Mixin（聚合入口）

对齐 Claude 模式：
- file_search: 搜索/列目录/定位文件 → 返回 workspace 相对路径；
               命中单张图片时直接返回 FileReadResult(type=image) 多模态注入视觉模型
- file_analyze: Excel/CSV 结构化读取转 Parquet
- file_delete / restore_file: 删除/恢复文件（拆到 file_delete_mixin.py）
- social_crawler: 社交媒体爬虫（拆到 crawler_tool_mixin.py）

通过 Mixin 继承组合到 ToolExecutor。
依赖宿主类提供：self.user_id, self.org_id, self.conversation_id
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict

from loguru import logger

from config.file_call_contract import FILE_LISTING_GUIDANCE
from services.agent.crawler_tool_mixin import CrawlerToolMixin
from services.agent.file_delete_mixin import FileDeleteMixin
from services.agent.file_describe_mixin import FileDescribeMixin
from services.agent.file_listing_archive import listing_index
from services.file_query_extensions import listing_count


__all__ = ["FileToolMixin", "CrawlerToolMixin"]


def _listing_facts(data, sources, rows=(), total=0):
    """Keep the enumerator's explicit limit flag independent of row count."""
    truncated = data.get("truncated")
    facts = {"workspace_sources": sources}
    if type(truncated) is bool:
        facts.update(coverage="partial" if truncated else "complete", truncated=truncated)
    if rows:
        facts["file_listing_archive"] = listing_index(rows, total, scope="workspace", truncated=truncated)
    return facts


class FileToolMixin(FileDescribeMixin, FileDeleteMixin):
    """文件操作工具 Mixin（搜索 + 分析 + 删除恢复继承自 FileDeleteMixin）"""

    def _make_file_handler(
        self, tool_name: str,
    ) -> Callable[..., Coroutine[Any, Any, Any]]:
        """为指定文件工具创建 handler"""
        async def handler(args: Dict[str, Any]) -> Any:
            return await self._file_dispatch(tool_name, args)
        return handler

    async def _file_dispatch(
        self, tool_name: str, args: Dict[str, Any],
    ) -> Any:
        """文件工具统一调度"""
        from core.config import get_settings
        from services.agent.agent_result import AgentResult
        from services.file_executor import FileExecutor
        from services.file_resources import FileTargetError

        settings = get_settings()
        if not settings.file_workspace_enabled:
            return AgentResult(
                summary="文件操作功能已关闭，请联系管理员启用",
                status="error",
                error_message="Feature disabled: file_workspace_enabled=false",
                metadata={"retryable": False},
            )

        executor = FileExecutor(
            workspace_root=settings.file_workspace_root,
            # ToolExecutor exposes workspace_user_id; keep the Mixin usable by
            # lightweight hosts/tests that only provide the legacy user_id.
            user_id=getattr(self, "workspace_user_id", self.user_id),
            org_id=self.org_id,
        )

        from services.conversation_state import ConversationPauseRequested
        from services.tools.feedback import BudgetExhausted, LeaseExpired
        from services.tools.resource_access import ResourceAccessError
        try:
            if tool_name == "file_search":
                return await self._file_search(executor, args, settings)
            if tool_name == "file_analyze":
                return await self._file_analyze(executor, args, settings)
            if tool_name == "file_delete":
                return await self._file_delete(executor, args, settings)
            if tool_name == "restore_file":
                return await self._restore_file(executor, args, settings)
        except (ConversationPauseRequested, BudgetExhausted, LeaseExpired):
            raise
        except FileTargetError as e:
            return AgentResult(
                summary=str(e), status="error", error_message=str(e),
                metadata={"retryable": False, "error_code": e.code,
                          "candidates": list(e.candidates), "recovery": e.recovery,
                          "resource_scope": e.scope or args.get("scope", "current")},
            )
        except PermissionError as e:
            return AgentResult(
                summary=str(e) if isinstance(e, ResourceAccessError) else "权限不足，请核对当前文件授权。",
                status="error", error_message=getattr(e, "code", "RESOURCE_ACTION_DENIED"),
                metadata={"retryable": False},
            )
        except Exception as e:
            logger.error("ToolExecutor {} | reason={}", tool_name, type(e).__name__)
            return AgentResult(
                summary="文件操作未完成，请先核实已有结果和当前授权。", status="error",
                error_message="FILE_OPERATION_FAILED", metadata={"retryable": False},
            )

        return AgentResult(
            summary=f"Unknown file tool: {tool_name}",
            status="error",
            error_message=f"Unknown tool: {tool_name}",
            metadata={"retryable": False},
        )

    # ================================================================
    # file_search：搜索/列目录/定位文件（纯搜索，不做转换）
    # ================================================================

    async def _file_search(
        self, executor: Any, args: Dict[str, Any], settings: Any,
    ) -> Any:
        """file_search 实现：搜索/列目录/定位文件，返回路径。不做 Parquet 转换。"""
        from services.agent.agent_result import AgentResult

        from services.tools.resource_access import ResourceSelections
        scope = ResourceSelections().scope(self, "file_search", args, executor)
        if getattr(self, "resource_manifest", None) is not None and scope != "workspace":
            return await self._search_manifest(executor, args)
        path = args.get("path", "")
        keyword = args.get("keyword", "")
        file_pattern = args.get("file_pattern", "")

        # ── 判断模式：指向单文件 vs 列目录/搜索 ──
        if path and not keyword and not file_pattern:
            try:
                target = executor.resolve_safe_path(path)
            except (ValueError, OSError):
                return AgentResult(
                    summary="路径无效，请核对工作区相对路径和访问权限。",
                    status="error",
                    error_message="FILE_PATH_UNAVAILABLE",
                    metadata={"retryable": True},
                )
            if Path(path).parent == Path(".") and not path.startswith(".") and not target.is_dir():
                from services.file_resources import FileTargetResolver
                target = FileTargetResolver(self, executor, scope=scope, action="list").resolve_search(path).path
            if target.is_file():
                return await self._describe_single_file(executor, str(target), scope=scope)
            if target.is_dir():
                return await self._list_directory(executor, args)
            return AgentResult(
                summary=f"未找到文件或目录: {path}",
                status="error",
                error_message=f"Path not found: {path}",
                metadata={"retryable": True},
            )

        # ── 有 keyword/file_pattern → 搜索模式 ──
        if keyword or file_pattern:
            return await self._search_files(executor, args)

        # ── 无参数 → 列出根目录 ──
        return await self._list_directory(executor, args)

    def _listing_read_hint(self, executor, lines: list[str], paths: Iterable[Path]) -> bool:
        """仅一张可用表格时保留逐行示例，多张表格共用一次参数说明。"""
        from services.tools.resource_access import resource_boundary
        access = resource_boundary(self)
        if sum(path.suffix.lower() in self._ANALYZE_EXTENSIONS
               and access.permits("read", str(path.relative_to(executor.workspace_root)))
               for path in paths) > 1:
            lines.append("按需读表时，file_analyze 只需传入目标表格下方的完整 resource_ref。")
            return False
        return True

    async def _search_manifest(
        self,
        executor: Any,
        args: Dict[str, Any],
    ) -> Any:
        """只检索当前任务冻结的资源，不扫描 Workspace。"""
        from services.agent.agent_result import AgentResult

        path = str(args.get("path") or "")
        from services.tools.resource_access import manifest_matches, resource_boundary
        if path and path != "." and not path.endswith("/") and not args.get("keyword") and not args.get("file_pattern"):
            candidate = executor.resolve_safe_path(path)
            if not candidate.is_dir():
                from services.file_resources import FileTargetResolver
                target = FileTargetResolver(self, executor, scope="current", action="list").resolve_search(path).path
                return await self._describe_single_file(executor, str(target), scope="current")
        assets = manifest_matches(self.resource_manifest, args, resource_boundary(self))
        if not assets:
            return AgentResult(
                summary="当前任务资源中未找到匹配文件",
                status="empty",
                metadata={"resource_scope": "current"},
            )
        if (path and path != "." and not path.endswith("/") and len(assets) == 1
                and not executor.resolve_safe_path(path).is_dir()):
            try:
                target = executor.resolve_safe_path(assets[0].workspace_path)
            except (FileNotFoundError, PermissionError, ValueError) as error:
                return AgentResult(
                    summary=f"当前任务文件不可用: {assets[0].name}",
                    status="error",
                    error_message=str(error),
                    metadata={"resource_scope": "current", "retryable": False},
                )
            return await self._describe_single_file(executor, str(target), scope="current")

        lines = [f"当前任务资源 | 共 {len(assets)} 项", "─" * 50]
        sources = {}
        rows = []
        targets = (executor.resolve_safe_path(asset.workspace_path) for asset in assets)
        available = [target if target.is_file() else None for target in targets]
        include_read_call = self._listing_read_hint(executor, lines, (path for path in available if path is not None))
        for position, (asset, target) in enumerate(zip(assets, available), 1):
            if target is None:
                lines.append(f"  [不可用] {asset.workspace_path}（文件不存在）")
                continue
            lines.append(self._file_reference_line(executor, target, sources=sources, include_read_call=include_read_call))
            rows.append((position, asset.workspace_path, sources["list"][-1]))
        if rows:
            lines.insert(1, FILE_LISTING_GUIDANCE)
        return AgentResult(
            summary="\n".join(lines),
            status="success",
            metadata={
                "resource_scope": "current",
                "workspace_sources": sources,
                "file_listing_archive": listing_index(rows, len(assets), scope="current", truncated=False),
                "asset_ids": [asset.asset_id for asset in assets],
            },
        )

    def _resource_query_options(self, executor, *, content=False, access=None):
        from services.tools.resource_access import resource_boundary
        if access is None:
            access = resource_boundary(self)
        # Preserve old direct FileExecutor callers. Filtering precedes result
        # limits and content search, so unauthorized hits never enter outputs.
        if any({"list", "read"} <= set(r.actions) and "." in r.directories for r in access.rules):
            return {}
        root = Path(executor.workspace_root)
        return {"path_filter": lambda path: access.permits(
            "list", str(executor.resolve_safe_path(str(path)).relative_to(root)), browse=True,
        ) and (not content or access.permits("read", str(
            executor.resolve_safe_path(str(path)).relative_to(root)) ))}

    def _directory_sources(self, executor, paths):
        from services.file_resources import FileTargetResolver, directory_version
        if not paths:
            return {}
        resolver = FileTargetResolver(self, executor, action="list")
        return {"browse": [
            resolver.codec.issue(str(path.relative_to(resolver.root)), directory_version(path))
            for path in paths
        ]}

    async def _list_directory(
        self, executor: Any, args: Dict[str, Any],
    ) -> Any:
        """列出目录内容，返回文件列表和 workspace 相对路径，注册到共享缓存"""
        from services.agent.agent_result import AgentResult

        data = await executor.file_list_entries(**self._resource_query_options(executor), **{
            k: v for k, v in args.items() if k in ("path", "show_hidden")
        })

        if data["error"]:
            return AgentResult(
                summary=data["error"], status="error",
                error_message=data["error"], metadata={"retryable": False},
            )
        paths = [Path(d["abs_path"]) for d in data["dirs"]]
        if data["path"] not in ("", "."):
            paths.append(executor.resolve_safe_path(data["path"]))
        sources = self._directory_sources(executor, paths)
        if not data["dirs"] and not data["files"]:
            return AgentResult(summary=f"目录为空: {data['path']}", status="empty", metadata=_listing_facts(data, sources))

        total = len(data["dirs"]) + len(data["files"])
        lines = [f"目录: {data['path']} | {listing_count(total, data['truncated'])}"]
        lines.append("─" * 50)

        include_read_call = self._listing_read_hint(executor, lines, (Path(entry["abs_path"]) for entry in data["files"]))
        for d in data["dirs"]:
            lines.append(f"  [目录] {d['name']}/")

        rows = []
        for position, entry in enumerate(data["files"], len(data["dirs"]) + 1):
            path = Path(entry["abs_path"])
            lines.append(self._file_reference_line(executor, path, sources=sources, include_read_call=include_read_call))
            rows.append((position, str(path.relative_to(executor.workspace_root)), sources["list"][-1]))

        if rows:
            lines.insert(1, FILE_LISTING_GUIDANCE)
        if data["truncated"]:
            lines.append("结果不完整，请缩小搜索范围；不能据此断言目标唯一。")
        return AgentResult(summary="\n".join(lines), status="success", metadata=_listing_facts(data, sources, rows, total))

    async def _search_files(self, executor: Any, args: Dict[str, Any]) -> Any:
        from services.agent.agent_result import AgentResult
        from services.tools.resource_access import resource_boundary
        access = resource_boundary(self)
        options = self._resource_query_options(executor, access=access, content=bool(args.get("search_content")))
        data = await executor.file_search_entries(**options, **{
            k: v for k, v in args.items()
            if k in ("keyword", "path", "search_content", "file_pattern")
        })
        if data["error"]:
            return AgentResult(summary=data["error"], status="error", error_message=data["error"])
        if not data["entries"]:
            from services.file_resources import empty_search_sources
            return AgentResult(
                summary="工作区获准搜索范围内未找到匹配文件", status="empty",
                metadata={"resource_scope": "workspace", **_listing_facts(data, empty_search_sources(access))},
            )
        total = len(data["entries"])
        file_count = sum(not hit["is_dir"] for hit in data["entries"])
        lines = [f"搜索结果 | {listing_count(total, data['truncated'])}"]
        # A complete page of matches need not be a complete file inventory.
        # Report the enumerator's verdict before the potentially long signed rows.
        complete_inventory = data["truncated"] is False and data.get("all_files_matched") is True
        if file_count and complete_inventory:
            whole = not options and args.get("path", ".") in ("", ".")
            scope = "整个获准工作区" if whole else "本次检索目录内的获准范围"
            lines.extend([
                f"文件覆盖：本次已递归扫描{scope}。可检索文件总数 {file_count}，已列出 {file_count}，未列出 0。"
                "所有可检索文件均已列出，包括其他命名和格式。",
                "以下是本次范围内的完整文件清单，可直接按用户要求筛选并展示。"
                "同一范围换词搜索只能得到其中的子集，不能发现新文件。",
            ])
        elif not data["truncated"]:
            lines.append("已递归查找本次授权范围，以下仅包含匹配项。")
        count_label = "本页列出" if data["truncated"] else "命中"
        lines.append(f"{count_label} {file_count} 个文件、{total - file_count} 个目录。目录单独计数。")
        if total > file_count:
            lines.append("目录也属于候选，不代表用户限定范围。")
        include_read_call = self._listing_read_hint(executor, lines, (
            Path(hit["abs_path"]) for hit in data["entries"] if not hit["is_dir"]
        ))
        sources = self._directory_sources(executor, [
            Path(hit["abs_path"]) for hit in data["entries"] if hit["is_dir"]
        ])
        rows = []
        for position, hit in enumerate(data["entries"], 1):
            if hit["is_dir"]:
                suffix = "（本次可检索范围内直属条目已全部列出，无需再展开）" if hit.get("children_complete") else ""
                lines.append(f"  [目录] {hit['path']}{suffix}")
            else:
                lines.append(self._file_reference_line(
                    executor, Path(hit["abs_path"]), sources=sources, include_read_call=include_read_call,
                ))
                rows.append((position, hit["path"], sources["list"][-1]))
                if hit["preview"] is not None:
                    sources.setdefault("read", []).append(sources["list"][-1])
                    lines.append(f"    行 {hit['line']}: {hit['preview']}")
        if rows:
            if complete_inventory:
                lines.append(f"覆盖核对：上面 {file_count} 个文件就是本次获准范围的全部可检索文件，"
                             "已包含所列目录及各级子目录中的文件。若只需列出符合条件的文件，可直接依据上述清单回答。")
            lines.append(FILE_LISTING_GUIDANCE)
        if data["truncated"]:
            lines.append("结果不完整，请缩小搜索范围；不能据此断言目标唯一。")
        return AgentResult(summary="\n".join(lines), status="success", metadata=_listing_facts(data, sources, rows, total))

    # ================================================================
    # file_analyze：数据文件结构读取（Excel/CSV → prescan → Parquet）
    # ================================================================

    _ANALYZE_EXTENSIONS = {".xlsx", ".xls", ".csv", ".tsv"}

    async def _file_analyze(
        self, executor: Any, args: Dict[str, Any], settings: Any,
    ) -> Any:
        """Analyze tabular files via the staged service.

        Security and timeout behavior remains explicit in the service:
        FileNotFoundError, PermissionError, retryable=False, wait_for,
        and _ENSURE_CACHE_TIMEOUT.
        """
        from services.agent.file_analysis_service import analyze_file

        return await analyze_file(self, executor, args, settings)
