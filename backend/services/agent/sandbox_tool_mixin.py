"""
代码执行沙盒工具 Mixin

从 tool_executor.py 拆出（500 行红线），承载：
- code_execute（沙盒执行 + 图片/图表透传 + 文件注册）
- sandbox 指标记录（metric + knowledge）
- workspace 备份注册（供 restore_file 查找）

通过 Mixin 继承组合到 ToolExecutor。
依赖宿主类提供：self.user_id, self.org_id, self.conversation_id
"""
from __future__ import annotations

from typing import Any, Dict, TYPE_CHECKING

if TYPE_CHECKING:
    from services.agent.agent_result import AgentResult

from loguru import logger


class SandboxToolMixin:
    """代码执行沙盒工具 Mixin"""

    async def _code_execute(self, args: Dict[str, Any]) -> "AgentResult":
        """在安全沙盒中执行 Python 代码"""
        import asyncio
        import time as _time

        from core.config import get_settings
        from services.agent.agent_result import AgentResult
        from services.sandbox.functions import build_sandbox_executor
        from services.sandbox.executor import execution_metadata, failure_result
        from services.task_execution.contracts import TaskState

        state = getattr(self, "_task_execution_state", None)
        managed = isinstance(state, TaskState) and state.image_binding_version >= 3
        code = args.get("code") or ""
        description = args.get("description", "")
        executor = None

        def failure(error=None, *, rejection=None):
            metadata = execution_metadata(code, managed_task=managed, executor=executor, failed=True)
            return failure_result(metadata, error, rejection=rejection)

        settings = get_settings()
        if not settings.sandbox_enabled:
            return failure(rejection="TOOL_POLICY_DENIED")
        if not code:
            return failure(rejection="TOOL_ARGUMENTS_INVALID")

        start_ms = int(_time.monotonic() * 1000)
        status = "success"
        result = ""

        try:
            # sandbox 超时受 budget 约束（防止 sandbox 120s 但 budget 只剩 30s）
            _timeout = settings.sandbox_timeout
            _budget = getattr(self, "_budget", None)
            if _budget is not None and hasattr(_budget, "remaining"):
                _timeout = min(_timeout, max(_budget.remaining, 5.0))

            # Scheduled runs have a separate resource and delivery contract.
            from services.tools.dispatcher import current_dispatch_call_id
            from services.tools.runtime_context import check_kernel_submission, request_context
            call_id = current_dispatch_call_id()
            dispatched = call_id is not None or managed
            scoped = getattr(self, "resource_access_boundary", None) is not None
            bound = request_context(self, call_id=call_id) if dispatched or scoped else None
            check_workspace = None
            view = None
            if bound is not None and bound.execution_mode == "interactive":
                from services.sandbox.workspace_scope import check_current
                from functools import partial
                check_workspace = partial(check_current, self, bound)
                check_workspace()

            elif getattr(self, "execution_mode", None) in ("scheduled", "preflight"):
                view = getattr(self, "scheduled_workspace", None)
                if view is None or view.owner is not self:
                    raise PermissionError("SCHEDULED_WORKSPACE_UNAVAILABLE")
                check_workspace = view.check
                check_workspace()

            # 路径协议:不再写 manifest(沙盒 get_file 已删除)
            # 仍维护 file_path_cache 状态(file_search/file_delete 用)
            if view is None:
                from services.agent.file_path_cache import get_file_cache
                _cache = get_file_cache(self.conversation_id)
                if not _cache._staging_dir:
                    _staging = self._get_staging_dir()
                    if _staging:
                        _cache.set_staging_dir(_staging)

            from services.sandbox.kernel_manager import get_kernel_manager
            executor = build_sandbox_executor(
                timeout=_timeout,
                max_result_chars=settings.sandbox_max_result_chars,
                user_id=self.workspace_user_id,
                org_id=self.org_id,
                conversation_id=self.conversation_id,
                kernel_manager=get_kernel_manager(),
                **({"scheduled_view": view} if view is not None else {}),
                **({"managed_task": True} if managed else {}),
            )
            if view is not None:
                view.manager = executor._kernel_manager
                executor.scheduled_file_sources = getattr(self, "scheduled_file_sources", ())
            if check_workspace is not None:
                executor._check_workspace = check_workspace
            if dispatched:
                executor._before_managed_submit = lambda: check_kernel_submission(self, bound)
            binding = getattr(self, '_chat_source_bindings', {}).get(call_id)
            if binding is not None and binding[1]['mode'] == 'exact':
                executor._expected_document_text = binding[1]['text']
            result = await executor.execute(code, description)
            # 产物透传由 tool_loop_executor._process_emit_markers 处理 (emit_payloads)
            # 此处不再需要 _chart_options/_image_dims 透传 (沙盒 IO 统一协议)

            # 从 stdout 提取文件名注册到路径缓存（替代 file_list 的缓存注册）
            if view is None and result.status == "success" and result.summary:
                self._register_files_from_output(result.summary)

            # AgentResult 状态 → 指标状态
            if result.is_failure:
                status = "timeout" if result.status == "timeout" else "failed"

            return result
        except Exception as e:
            from services.conversation_state import ConversationPauseRequested
            if isinstance(e, ConversationPauseRequested):
                raise
            status = "failed"
            result = failure(e)
            return result
        finally:
            # Fire-and-forget: 记录执行指标
            elapsed_ms = int(_time.monotonic() * 1000) - start_ms
            _result_text = result.summary if isinstance(result, AgentResult) else str(result)
            self._record_sandbox_metric(
                description=description,
                code=code,
                status=status,
                elapsed_ms=elapsed_ms,
                result_length=len(_result_text),
            )

            # 失败时触发知识提取
            if status == "failed":
                self._record_sandbox_knowledge(description, _result_text)

    def _record_sandbox_metric(
        self,
        description: str,
        code: str,
        status: str,
        elapsed_ms: int,
        result_length: int,
    ) -> None:
        """Fire-and-forget 记录沙盒执行指标"""
        import asyncio

        from services.sandbox.functions import compute_code_hash

        try:
            from services.knowledge_metrics import record_metric
            asyncio.create_task(
                record_metric(
                    db_source=self.db,
                    task_type="sandbox_execution",
                    model_id="python_sandbox",
                    status=status,
                    cost_time_ms=elapsed_ms,
                    params={
                        "description": description,
                        "code_hash": compute_code_hash(code),
                        "code_length": len(code),
                        "result_length": result_length,
                    },
                    user_id=self.user_id,
                    org_id=self.org_id,
                )
            )
        except Exception as e:
            logger.debug(f"Sandbox metric recording skipped | error={e}")

    def _record_sandbox_knowledge(self, description: str, error_result: str) -> None:
        """Fire-and-forget 记录沙盒失败知识"""
        import asyncio

        try:
            from services.knowledge_extractor import extract_and_save
            asyncio.create_task(
                extract_and_save(
                    db_source=self.db,
                    task_type="sandbox_execution",
                    model_id="python_sandbox",
                    status="failed",
                    error_message=f"[{description}] {error_result[:500]}",
                )
            )
        except Exception as e:
            logger.debug(f"Sandbox knowledge recording skipped | error={e}")

    def _record_deleted_files(self, deleted_meta: list[dict]) -> None:
        """Fire-and-forget 记录文件删除事件到 deleted_files 表（OSS 30 天延迟清理）"""
        import asyncio

        async def _do_record():
            try:
                from pathlib import Path as _Path
                from core.config import get_settings
                from services.knowledge_config import get_pg_connection, is_kb_available

                if not is_kb_available():
                    return
                conn_ctx = await get_pg_connection(self.db)
                if conn_ctx is None:
                    return

                settings = get_settings()
                ws_root = str(_Path(settings.file_workspace_root).resolve())

                async with conn_ctx as conn:
                    async with conn.cursor() as cur:
                        for item in deleted_meta:
                            resolved = item["resolved"]
                            if resolved.startswith(ws_root):
                                rel = resolved[len(ws_root):].lstrip("/")
                            else:
                                rel = item["raw"]
                            await cur.execute(
                                """
                                INSERT INTO deleted_files
                                    (org_id, user_id, relative_path, oss_object_key, purge_after)
                                VALUES
                                    (%(org_id)s, %(user_id)s, %(rel)s, %(oss_key)s,
                                     now() + interval '30 days')
                                """,
                                {
                                    "org_id": self.org_id,
                                    "user_id": self.user_id,
                                    "rel": rel,
                                    "oss_key": f"workspace/{rel}",
                                },
                            )
            except Exception as e:
                logger.debug(f"Deleted files recording skipped | error={e}")

        try:
            asyncio.create_task(_do_record())
        except Exception:
            pass

    def _register_files_from_output(self, stdout: str) -> None:
        """从 code_execute 输出中提取文件名并注册到共享路径缓存。

        LLM 在沙盒中 os.listdir 发现的文件通过此方法注册，
        后续 file_delete 的路径解析继续工作。
        """
        import re
        from pathlib import Path

        from services.agent.file_path_cache import get_file_cache
        from services.file_executor import FileExecutor

        if not stdout:
            return
        workspace_dir = self._get_workspace_dir()
        if not workspace_dir or not Path(workspace_dir).is_dir():
            return

        _DATA_EXTS = r"\.(?:xlsx|xls|csv|tsv|parquet|pdf|docx|pptx|txt|json|png|jpg)"
        _FILE_RE = re.compile(rf"['\"]([^'\"]*{_DATA_EXTS})['\"]", re.IGNORECASE)

        cache = get_file_cache(self.conversation_id)
        # _get_workspace_dir 已使用可信 workspace_owner，不再追加 actor 的目录。
        try:
            executor = FileExecutor(workspace_root=workspace_dir)
        except (OSError, ValueError):
            return  # 可选的路径登记不能把已完成的代码执行改为失败。

        for m in _FILE_RE.finditer(stdout):
            filename = m.group(1)
            try:
                target = executor.resolve_safe_path(filename)
                if not target.is_file():
                    continue
            except (OSError, ValueError):
                continue
            relative = str(target.relative_to(Path(executor.workspace_root)))
            cache.register(relative, workspace=str(target))

    def _register_staging_files(self, result: "AgentResult") -> None:
        """从工具结果中提取 staging 文件路径，注册到共享路径缓存。"""
        from pathlib import Path

        from services.agent.file_path_cache import get_file_cache
        from services.file_executor import FileExecutor

        if not result or not result.summary:
            return

        staging_dir = self._get_staging_dir()
        if not staging_dir or not Path(staging_dir).is_dir():
            return
        # 内部产物仅允许当前会话 staging；普通文件入口仍禁止直接访问 staging。
        try:
            executor = FileExecutor(workspace_root=staging_dir)
        except (OSError, ValueError):
            return
        cache = get_file_cache(self.conversation_id)

        def register(path: str, filename: str) -> bool:
            try:
                target = executor.resolve_safe_path(path)
                if not target.is_file():
                    return False
            except (OSError, ValueError):
                return False
            # ERP 产出：parquet 就是源文件，两个地址相同。
            cache.register(filename, workspace=str(target), parquet=str(target))
            return True

        # 从 file_ref 注册（结构化路径，最可靠）
        if hasattr(result, "file_ref") and result.file_ref:
            fr = result.file_ref
            if fr.path and register(fr.path, fr.filename):
                return

        # 兜底:从 summary 文本中提取 staging 文件名(同时兼容新旧格式)
        # 新格式: staging/x.parquet (相对路径)
        # 旧格式: STAGING_DIR + '/x.parquet' (保留正则,向后兼容历史 messages)
        import re
        _STAGING_RE = re.compile(
            r"(?:STAGING_DIR\s*\+\s*'/|['\"]staging/)([^'\"]+)['\"]?"
        )
        for m in _STAGING_RE.finditer(result.summary):
            filename = m.group(1)
            register(filename, filename)

    def _get_staging_dir(self) -> str:
        """获取当前用户的 staging 目录"""
        try:
            from core.config import get_settings
            from core.workspace import resolve_staging_dir
            settings = get_settings()
            return resolve_staging_dir(
                settings.file_workspace_root,
                getattr(self, "workspace_user_id", self.user_id),
                self.org_id,
                self.conversation_id or "default",
            )
        except Exception:
            return ""

    def _get_workspace_dir(self) -> str:
        """获取当前用户的 workspace 目录"""
        try:
            from core.config import get_settings
            from core.workspace import resolve_workspace_dir
            settings = get_settings()
            return resolve_workspace_dir(
                settings.file_workspace_root,
                getattr(self, "workspace_user_id", self.user_id),
                self.org_id,
            )
        except Exception:
            return ""
