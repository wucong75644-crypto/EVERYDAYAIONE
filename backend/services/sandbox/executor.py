"""
沙盒执行器 — 三引擎产物协议(Phase 2)

主进程负责: AST 验证 + 子进程生命周期管理 + 三引擎产物聚合。
子进程负责: chdir + exec 用户代码 + 返回结果(sandbox_worker.py)。

产物三引擎(任一捕获即送达,完全冗余):
  A. Jupyter mimebundle 协议(emit_auto_hooks.py):
     plt.show/fig.show/Chart.show/display() + _repr_*_ 自动出图
  B. Runtime 写盘 diff(_auto_emit_missed):
     扫 output_dir 新增/修改文件 → 按扩展名自动构造 emit_image/file payload
  C. LLM 显式 emit(emit_protocol.py):
     emit_chart/diagram/file/image/table 显式声明,提供 title/label

去重: LLM emit + auto diff 触发同一文件时,以 LLM emit 为准(保留 title/label)。
详见 docs/document/TECH_沙盒产物协议.md
"""

import hashlib
import os
import time as _time
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from services.agent.agent_result import AgentResult
from services.sandbox.validators import validate_code


_SESSION_HINTS = {
    "new": "新建内核，历史变量可能失效，未自动重放。",
    "rebuilt": "内核已重建，历史变量已失效，未自动重放。",
    "reused": "已复用当前内核。",
}


# 产物 → LLM 占位提示模板(让 LLM 知道已 emit,防止重复)
_EMIT_HINT_TEMPLATES = {
    "chart": "📊 图表已生成: {label}（前端将自动渲染）",
    "diagram": "🧭 关系图已生成: {label}（前端将自动渲染）",
    "file":  "📎 文件已生成: {label}",
    "image": "🖼️ 图片已生成: {label}（前端将自动展示）",
    "table": "📋 表格已生成: {label}（前端将自动渲染）",
}


def _append_emit_hints(stdout: str, payloads: list[dict], *, delivery=None) -> str:
    """在 stdout 末尾追加产物占位提示。

    产物 payload 走独立通道传给前端,LLM 不看;但要让 LLM 知道"已 emit",
    不要重复 emit。
    """
    if not payloads:
        return stdout
    hints: list[str] = []
    counts = dict(url_returned=0, workspace_only=0, unconfirmed=0)
    for p in payloads:
        kind = p.get("kind", "?")
        tmpl = _EMIT_HINT_TEMPLATES.get(kind)
        if not tmpl:
            hints.append(f"[已 emit:{kind}]")
            continue
        label = (
            p.get("title")
            or p.get("label")
            or p.get("name")
            or ("(无标题)" if kind == "table" else "")
        )
        if kind in {"file", "image"}:
            url, path = p.get("url"), p.get("workspace_path")
            if isinstance(url, str) and url.strip():
                counts["url_returned"] += 1
                state = "已返回下载地址，未验证下载"
            elif isinstance(path, str) and path.strip():
                counts["workspace_only"] += 1
                state = "已提供工作区路径，未验证下载"
            else:
                counts["unconfirmed"] += 1
                hints.append(f"收到产物生成记录 {label}，尚未确认可下载，请勿重复执行。")
                continue
            if isinstance(path, str) and path.strip() and not os.path.isabs(path):
                state += f"，{path}"
            hints.append(f"{tmpl.format(label=label)}（{state}）")
            continue
        hints.append(tmpl.format(label=label))
    if not hints:
        return stdout
    if any(counts.values()):
        if delivery is not None:
            delivery["file_delivery"] = counts
        if counts["workspace_only"] or counts["unconfirmed"]:
            hints.insert(0, "[file_delivery " + " ".join(f"{k}={v}" for k, v in counts.items())
                         + "] 计算完成，部分或全部产物尚无下载地址。请勿宣称全部交付或重复运行代码。")
    hint_text = "\n".join(hints)
    if stdout and stdout.strip() and stdout != "代码执行成功（无输出）":
        return stdout.rstrip() + "\n" + hint_text
    return hint_text


# 用于漏 emit 告警的常见产物扩展名
_PRODUCT_EXTS = frozenset({
    ".xlsx", ".xls", ".csv", ".tsv",
    ".png", ".jpg", ".jpeg", ".svg", ".pdf",
    ".docx", ".pptx",
})


def execution_metadata(code, *, managed_task, executor, failed=False):
    """A missing executor here means construction has not reached kernel dispatch."""
    checksum = hashlib.sha256(code.encode()).hexdigest()
    submitted = executor is not None and executor._code_submitted
    reply = (executor._kernel_reply or {}) if submitted else {}
    finished = (reply.get("code_sha256") == checksum and reply.get("request_id")
                and reply.get("status") in {"ok", "error"})
    phase = "not_started" if not submitted else "finished" if finished else "unknown"
    metadata = {}
    if reply.get("kernel_session") in _SESSION_HINTS:
        metadata["kernel_session"] = reply["kernel_session"]
    if phase == "unknown":
        metadata.update(submission_state="uncertain", retryable=False)
    elif phase == "not_started":
        metadata["submission_state"] = "not_dispatched"
    elif failed:
        metadata["submission_state"] = "failed"
    if managed_task:
        metadata["code_execution"] = {
            "code_sha256": checksum, "phase": phase,
            "kernel_status": reply.get("status"), "request_id": reply.get("request_id"),
        }
    return metadata


def failure_result(metadata, error=None, *, rejection=None):
    from services.tools.feedback import classify, feedback
    stage = metadata["submission_state"]
    if stage == "uncertain":
        kind = "TOOL_OUTCOME_UNKNOWN"
    elif stage == "not_dispatched":
        kind = rejection or (
            "TOOL_PERMISSION_DENIED" if isinstance(error, PermissionError)
            else classify(error, handler_started=False)
        )
    else:
        kind = "TOOL_EXECUTION_FAILED"
    message = feedback(kind, "not_started" if stage == "not_dispatched" else stage)
    return AgentResult(summary=message, status="error", error_message=message,
                       metadata={**metadata, "retryable": False, "public_error_code": kind})


class SandboxExecutor:
    """通用 Python 代码沙盒执行器"""

    def __init__(
        self,
        timeout: float = 120.0,
        max_result_chars: int = 8000,
        output_dir: Optional[str] = None,
        staging_dir: Optional[str] = None,
        workspace_dir: Optional[str] = None,
        kernel_manager=None,
        conversation_id: str = "",
        skills_dir: str = "",
        user_id: str = "",
        org_id: Optional[str] = None,
        managed_task: bool = False,
    ) -> None:
        self._timeout = timeout
        self._max_result_chars = max_result_chars
        self._output_dir = output_dir        # 沙盒输出目录("下载/")
        self._staging_dir = staging_dir      # staging 数据目录(中间产物)
        self._workspace_dir = workspace_dir  # 用户 workspace 目录
        self._skills_dir = skills_dir        # 文件处理技能目录(只读)
        self._kernel_manager = kernel_manager  # KernelManager(有状态模式)
        self._conversation_id = conversation_id
        self._user_id = user_id              # 给 emit_file/image 上传 OSS 用
        self._org_id = org_id                # 给 emit_file/image 上传 OSS 用
        self._managed_task = managed_task
        self.scheduled_file_sources: tuple[str, ...] | None = None
        self._scheduled_view = None
        self._kernel_reply = None
        self._code_submitted = False

    def _fingerprint_managed_outputs(self,payloads):
        from services.file_executor import FileExecutor
        from services.file_resources import content_digest,file_version
        from pathlib import Path
        files=FileExecutor(self._workspace_dir,create_root=False)
        for payload in payloads:
            if payload.get('kind') not in {'file','image'}:continue
            target=files.resolve_safe_path(payload.get('workspace_path') or payload.get('path',''))
            if target.name!=payload.get('name') or target.stat().st_size!=payload.get('size'):
                raise ValueError('SANDBOX_OUTPUT_CHANGED')
            version=file_version(target);checksum=content_digest(target)
            if file_version(target)!=version:raise ValueError('SANDBOX_OUTPUT_CHANGED')
            payload.update(workspace_path=target.relative_to(Path(files.workspace_root)).as_posix(),
                content_sha256=checksum,file_version=list(version))
            if payload.get("kind") == "file" and not payload.get("failed"):
                # Keep raw filesystem metadata inside the verified tool receipt.
                payload["delivery_version"] = hashlib.sha256(
                    f"{checksum}:{version}".encode()
                ).hexdigest()

    def _verify_workspace(self):
        check = getattr(self, "_check_workspace", None)
        if check is not None:
            check()

    async def execute(
        self, code: str, description: str = "",
    ) -> AgentResult:
        from services.workspace_coordination import workspace_lock
        if not self._workspace_dir:
            return await self._execute_coordinated(code, description)
        async with workspace_lock(self._scheduled_view.host if self._scheduled_view else self._workspace_dir, write=True):
            return await self._execute_coordinated(code, description)

    async def _execute_coordinated(
        self, code: str, description: str = "",
    ) -> AgentResult:
        """执行 Python 代码并返回结构化结果。

        流派 2 多字段协议(对齐 OpenAI/Anthropic Code Execution):
          - stdout: 文本输出(进 LLM 上下文,受截断管控)
          - emit_payloads: 结构化产物 list[dict](独立通道,完整传输)

        产物通过 emit_chart/file/image/table API 由 sandbox 收集,
        kernel_worker JSON-Line 协议独立字段传回,不再走 [EMIT] inline marker。
        """
        # 1. AST 安全验证(主进程,快速拦截)
        error = validate_code(code)
        self._kernel_reply = None
        self._code_submitted = False
        if error:
            return AgentResult(
                summary=f"代码验证失败:\n{error}",
                status="error",
                error_message=error,
                metadata={"retryable": True, "public_error_code": "TOOL_ARGUMENTS_INVALID", **execution_metadata(
                    code, managed_task=self._managed_task, executor=self, failed=True)},
            )

        logger.info(
            f"SandboxExecutor | desc={description} | "
            f"code_len={len(code)} | subprocess=spawn"
        )

        self._verify_workspace()
        # 2. 快照 output_dir(执行后比对,漏 emit 时打 WARNING)
        snapshot_before = self._snapshot_output_dir()
        scheduled_before = None
        if self.scheduled_file_sources is not None and self._output_dir and self._workspace_dir:
            from services.workspace_coordination import finish_file_io
            from services.sandbox.output_receipts import output_versions
            scheduled_before = await finish_file_io(
                output_versions, self._workspace_dir, self._output_dir, snapshot_before,
                self.scheduled_file_sources,
            )

        # 3. 执行代码 → 拿到 stdout(截断后) + emit_payloads(完整)
        view = self._scheduled_view
        if view is not None:
            from services.workspace_coordination import finish_file_io
            private_before = await finish_file_io(view.snapshot)
        status, stdout, payloads = await self._execute_code(code)
        self._verify_workspace()
        # Only a successful host-side fingerprint can identify a delivered file.
        for payload in payloads:
            if payload.get("kind") == "file":
                payload.pop("delivery_version", None)
                payload.pop("file_version", None)
                payload.pop("content_sha256", None)

        metadata = execution_metadata(code, managed_task=self._managed_task, executor=self, failed=status != "ok")
        if metadata.get("submission_state") == "uncertain":
            return failure_result(metadata)

        logger.info(
            f"SandboxExecutor result | desc={description} | "
            f"stdout_len={len(stdout)} | emit_count={len(payloads)}"
        )

        hint = _SESSION_HINTS.get(metadata.get("kernel_session"))
        if hint:
            stdout = f"{hint}\n{stdout}"
        if status != "ok":
            return AgentResult(
                summary=stdout.lstrip("❌⏱ "),
                status="timeout" if status == "timeout" else "error",
                error_message=stdout,
                emit_payloads=payloads,
                metadata={"retryable": True, **metadata},
            )

        if view is not None:
            self._scheduled_changes = await finish_file_io(view.publish, private_before, payloads)
        # 4. file/image 类 payload 上传 OSS(原地写回 url/workspace_path)
        if payloads:
            await self._upload_payload_files(payloads)
            logger.info(
                f"[EMIT] payloads | conv={self._conversation_id[:8]} | "
                f"count={len(payloads)} | kinds={[p.get('kind') for p in payloads]}"
            )

        # 5. Engine B: 写盘 diff 兜底 — 扫 output_dir 新增/修改文件,
        #    LLM 漏 emit 时自动构造 payload + OSS 上传 + 加入 emit_payloads
        #    (对齐 Anthropic Code Execution runtime hook)
        self._verify_workspace()
        auto_payloads = await self._auto_emit_missed(snapshot_before, payloads)
        if auto_payloads:
            payloads.extend(auto_payloads)
        if payloads and scheduled_before is not None:
            from services.workspace_coordination import finish_file_io
            from services.sandbox.output_receipts import generated_outputs
            metadata["generated_output_digests"] = await finish_file_io(
                generated_outputs, self._workspace_dir, self._output_dir, scheduled_before, payloads,
            )
        if self._managed_task and payloads:
            from services.workspace_coordination import finish_file_io
            await finish_file_io(self._fingerprint_managed_outputs,payloads)

        # 6. stdout 追加占位提示(让 LLM 知道产物已生成,不要重复 emit)
        self._verify_workspace()
        summary = _append_emit_hints(stdout, payloads, delivery=metadata)

        return AgentResult(
            summary=summary,
            status="success",
            emit_payloads=payloads,
            metadata=metadata,
        )

    async def _execute_code(self, code: str) -> tuple[str, str, list[dict[str, Any]]]:
        """只派发一次。内核退出不能证明代码未执行，后续调用由 get_or_create 清理死内核。"""
        if not (self._kernel_manager and self._conversation_id):
            return "error", "❌ 沙盒服务未就绪,请稍后重试", []

        async def before_dispatch():
            before = getattr(self, "_before_managed_submit", None)
            if before is not None:
                await before()
            self._verify_workspace()
            self._code_submitted = True

        try:
            ready = await self._kernel_manager.get_or_create(
                self._conversation_id, str(self._scheduled_view.root) if self._scheduled_view else self._workspace_dir or "",
                self._staging_dir or "",
                str(self._scheduled_view.root / "下载") if self._scheduled_view else self._output_dir or "",
                skills_dir=self._skills_dir,
            )
            if not ready:
                return "error", "❌ 沙盒内核启动失败,请稍后重试", []

            return await self._kernel_manager.execute(
                self._conversation_id, code, self._timeout,
                before_dispatch=before_dispatch,
                response_observer=lambda reply: setattr(self, "_kernel_reply", reply),
            )
        except (KeyError, RuntimeError, OSError) as error:
            logger.warning("Kernel 执行失败 | error={}", error)
            raise

    def _snapshot_output_dir(self) -> dict[str, tuple[float, int]]:
        """快照 output_dir 现有文件 (执行前调用,用于漏 emit 告警)。"""
        files: dict[str, tuple[float, int]] = {}
        if not self._output_dir:
            return files
        dp = Path(self._output_dir)
        if dp.exists():
            for f in dp.iterdir():
                if f.is_file():
                    st = f.stat()
                    files[f.name] = (st.st_mtime, st.st_size)
        return files

    async def _upload_payload_files(self, payloads: list[dict]) -> None:
        """共用 OSS 上传逻辑(Engine B 自动检测 + Engine C LLM emit 都调用)。

        对 kind in (file, image) 的 payload 调 upload_to_payload 拿 CDN url,
        把 url/mime_type/workspace_path 写回 payload(原地修改)。
        """
        if self._scheduled_view and self._scheduled_view.preflight:
            for payload in payloads:
                if payload.get("kind") in ("file", "image"):
                    path = Path(payload["path"])
                    if path.is_absolute():
                        path = path.relative_to(self._scheduled_view.root)
                    payload.update(path=path.as_posix(), workspace_path=path.as_posix())
                    payload.pop("url", None)
            return
        from services.file_upload import upload_to_payload

        file_image = [p for p in payloads if p.get("kind") in ("file", "image")]
        for p in file_image:
            rel_path = p.get("path", "")
            name = p.get("name") or os.path.basename(rel_path)
            size = p.get("size", 0)
            if self._workspace_dir:
                from services.file_executor import FileExecutor
                files = FileExecutor(self._workspace_dir, create_root=False)
                target = files.resolve_safe_path(rel_path)
                if target.name != name:
                    raise PermissionError("交付文件名与工作区路径不符")
                host_dir = str(target.parent)
            else:
                host_dir = self._output_dir or ""

            if not (host_dir and os.path.exists(os.path.join(host_dir, name))):
                logger.warning(
                    f"[EMIT] {p.get('kind')} file 不存在 | path={rel_path}"
                )
                continue
            expected = getattr(self, '_expected_document_text', None)
            if expected is not None and name.lower().endswith('.docx'):
                from docx import Document
                document = Document(os.path.join(host_dir, name))
                if '\n'.join(p.text for p in document.paragraphs) != expected or document.tables:
                    raise ValueError('CHAT_SOURCE_DOCUMENT_MISMATCH')
            self._verify_workspace()
            uploaded = await upload_to_payload(
                name, size, host_dir, self._user_id, self._org_id,
            )
            if uploaded:
                p["url"] = uploaded.get("url", "")
                p["mime_type"] = uploaded.get("mime_type", "")
                if "workspace_path" in uploaded:
                    p["workspace_path"] = uploaded["workspace_path"]
                if not p.get("size"):
                    p["size"] = uploaded.get("size", 0)

    async def _auto_emit_missed(
        self,
        snapshot_before: dict[str, tuple[float, int]],
        existing_payloads: list[dict],
    ) -> list[dict]:
        """Engine B: 写盘 diff 兜底 — output_dir 新增/修改文件自动 emit。

        扫 output_dir 比对 snapshot, 找出 LLM 没显式 emit 但写到下载目录的文件,
        按扩展名分类(image vs file), 自动上传 OSS, 返回 payload list 供合并。

        去重: 跳过 LLM 已显式 emit 的文件(以 LLM emit 为准,保留 title/label)。

        对齐 Anthropic Code Execution runtime hook — LLM 不调 emit 也能送达前端。
        """
        if not self._output_dir:
            return []
        dp = Path(self._output_dir)
        if not dp.exists():
            return []

        # 显式交付仅覆盖同一路径。同名但不同目录的文件各自交付。
        workspace = Path(self._workspace_dir or dp.parent)
        emitted_paths = {
            (workspace / path).resolve()
            for p in existing_payloads
            if p.get("kind") in ("file", "image")
            and (path := p.get("path") or p.get("workspace_path"))
        }

        # 图片扩展名集合(其余视为通用文件)
        _IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".bmp"})

        new_payloads: list[dict] = []
        for f in dp.iterdir():
            if self._scheduled_view and f.relative_to(workspace) not in self._scheduled_changes:
                continue
            if not f.is_file():
                continue
            if f.suffix.lower() not in _PRODUCT_EXTS:
                continue
            if f.is_symlink() or f.resolve() in emitted_paths:
                continue  # LLM 已显式 emit,跳过
            st = f.stat()
            old = snapshot_before.get(f.name)
            if old and old == (st.st_mtime, st.st_size):
                continue  # 未变化,旧文件不算产物

            # 按扩展名构造 payload
            if f.suffix.lower() in _IMAGE_EXTS:
                from services.sandbox.emit_protocol import build_image_payload
                try:
                    payload = build_image_payload(str(f), alt=f.name)
                except Exception as e:
                    logger.warning(f"[AUTO_EMIT] image payload 构造失败 | file={f.name} | err={e}")
                    continue
            else:
                from services.sandbox.emit_protocol import build_file_payload
                try:
                    payload = build_file_payload(str(f))
                except Exception as e:
                    logger.warning(f"[AUTO_EMIT] file payload 构造失败 | file={f.name} | err={e}")
                    continue
            payload["auto_detected"] = True
            new_payloads.append(payload)

        if not new_payloads:
            return []

        logger.info(
            f"[AUTO_EMIT] LLM 漏 emit 自动兜底 | "
            f"files={[p.get('name') for p in new_payloads]} | "
            f"conv={self._conversation_id[:8]}"
        )
        # OSS 上传 + 写回 url/mime_type/workspace_path
        await self._upload_payload_files(new_payloads)
        return new_payloads
