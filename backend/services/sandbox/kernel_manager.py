"""
Kernel 进程池管理器

按 conversation_id 分配持久 Python 进程，变量跨调用保留。
空闲超时回收，满池时仅驱逐空闲内核，全部忙时拒绝创建。

生命周期：
  - main.py lifespan 启动时初始化（start）
  - main.py lifespan 关闭时清理（shutdown）
  - cleanup_idle 定时任务每 60 秒扫描回收

通信协议：
  - 通过 stdin/stdout JSON-Line 与 kernel_worker.py 交互
  - 详见 kernel_worker.py 文档
"""

import asyncio
import json
import logging
import platform
import signal
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# nsjail 路径查找
_NSJAIL_PATH: Optional[str] = shutil.which("nsjail")

# 模块级单例（main.py lifespan 中初始化）
_instance: Optional["KernelManager"] = None


def get_kernel_manager() -> Optional["KernelManager"]:
    """获取全局 KernelManager 实例（未初始化时返回 None）"""
    return _instance


def set_kernel_manager(manager: Optional["KernelManager"]) -> None:
    """设置全局 KernelManager 实例（main.py lifespan 调用）"""
    global _instance
    _instance = manager


@dataclass
class Kernel:
    """单个 Kernel 实例"""
    conversation_id: str
    process: asyncio.subprocess.Process
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created_at: float = field(default_factory=time.monotonic)
    last_active: float = field(default_factory=time.monotonic)
    # 宿主机路径（给 executor 文件上传用）
    host_workspace: str = ""
    host_staging: str = ""
    host_output: str = ""
    next_session: str = "new"


def _make_pdeathsig_fn():
    """创建 preexec_fn：父进程死亡时子进程收 SIGTERM（Linux only）"""
    if platform.system() != "Linux":
        return None
    try:
        import ctypes
        import signal
        _libc = ctypes.CDLL("libc.so.6", use_errno=True)
        _PR_SET_PDEATHSIG = 1

        def _set_pdeathsig():
            _libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)

        return _set_pdeathsig
    except (OSError, AttributeError):
        return None


class KernelManager:
    """Kernel 进程池管理器"""

    MAX_KERNELS = 4           # 最大同时存活 Kernel 数
    IDLE_TIMEOUT = 1200.0     # 空闲 20 分钟回收
    MAX_LIFETIME = 1800.0     # 最大存活 30 分钟强制重建
    READY_TIMEOUT = 10.0      # 无进度及单文件内核的就绪上限
    COLD_START_GRACE = 5.0    # 普通内核确认开始加载依赖后最多额外等待一次
    CLEANUP_INTERVAL = 60.0   # 清理扫描间隔

    def __init__(self, nsjail_cfg: Optional[str] = None):
        """
        Args:
            nsjail_cfg: nsjail 配置文件路径（None 则不使用 nsjail）
        """
        self._kernels: Dict[str, Kernel] = {}
        # 同一事件循环内先占位再 await。替换时旧进程退出前仍占用原槽。
        self._creating: set[str] = set()  # 包含正在等待驱逐的创建请求
        self._reserved: set[str] = set()  # 启动中或退出中的进程
        self._retired: dict[str, None] = {}  # 仅记最近回收的会话，不保存代码或数据
        self._isolated_runs: set[asyncio.Task] = set()
        self._nsjail_cfg = nsjail_cfg
        self._cleanup_task: Optional[asyncio.Task] = None
        self._pdeathsig_fn = _make_pdeathsig_fn()
        self._started = False
        # backend 目录（kernel_worker 作为模块启动时需要 cwd）
        self._backend_dir = str(Path(__file__).resolve().parent.parent.parent)

    async def start(self) -> None:
        """启动清理定时任务"""
        if self._started:
            return
        if self._nsjail_cfg and _NSJAIL_PATH:
            from .single_file_jail import recover_abandoned
            try:
                await asyncio.to_thread(recover_abandoned)
            except OSError:
                logger.error("Isolated run cleanup unavailable")
        self._started = True
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        logger.info("KernelManager started | max_kernels=%d idle_timeout=%ds",
                     self.MAX_KERNELS, int(self.IDLE_TIMEOUT))

    async def shutdown(self) -> None:
        """关闭所有 Kernel 并停止清理任务"""
        self._started = False
        runs = tuple(self._isolated_runs)
        for run in runs:
            run.cancel()
        if runs:
            await asyncio.gather(*runs, return_exceptions=True)
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

        # 并发关闭所有 Kernel
        conv_ids = list(self._kernels.keys())
        if conv_ids:
            await asyncio.gather(
                *(self._destroy_kernel(cid) for cid in conv_ids),
                return_exceptions=True,
            )
        logger.info("KernelManager shutdown | destroyed=%d kernels", len(conv_ids))

    def active_count(self) -> int:
        """当前活跃 Kernel 数"""
        return len(self._kernels)

    async def get_or_create(
        self,
        conversation_id: str,
        workspace_dir: str,
        staging_dir: str,
        output_dir: str,
        skills_dir: str = "",
    ) -> bool:
        """获取或创建 Kernel

        Args:
            conversation_id: 对话 ID
            workspace_dir: 宿主机 workspace 路径
            staging_dir: 宿主机 staging 路径
            output_dir: 宿主机 output 路径
            skills_dir: 文件处理技能目录（只读）

        Returns:
            True = Kernel 可用，False = 本次无法派发
        """
        if conversation_id in self._creating or conversation_id in self._reserved:
            return False
        kernel = self._kernels.get(conversation_id)
        if kernel:
            if self._is_alive(kernel) and not self._expired(kernel):
                kernel.last_active = time.monotonic()
                return True
            if kernel.lock.locked():
                return False
            await self._destroy_kernel(conversation_id)

        self._creating.add(conversation_id)
        try:
            if len(self._kernels) + len(self._reserved) >= self.MAX_KERNELS:
                if not await self._evict_idle():
                    return False
            self._reserved.add(conversation_id)
            kernel = await self._spawn_kernel(
                conversation_id, workspace_dir, staging_dir, output_dir,
                skills_dir=skills_dir,
            )
            if conversation_id in self._retired:
                kernel.next_session = "rebuilt"
                del self._retired[conversation_id]
            self._kernels[conversation_id] = kernel
            logger.info("Kernel 创建成功 | conv=%s active=%d",
                        conversation_id[:8], len(self._kernels))
            return True
        except Exception as e:
            # Exception text may include stderr, command arguments and host paths.
            logger.error("Kernel 创建失败 | error_type=%s", type(e).__name__)
            return False
        finally:
            self._reserved.discard(conversation_id)
            self._creating.remove(conversation_id)

    async def execute(
        self,
        conversation_id: str,
        code: str,
        timeout: float,
        *, response_observer=None, before_dispatch=None,
    ) -> Tuple[str, str, list]:
        """向 Kernel 发送代码并等待结果

        Args:
            conversation_id: 对话 ID
            code: 用户代码
            timeout: 执行超时（秒）

        Returns:
            (status, stdout, emit_payloads):
              - status: "ok" | "error" | "timeout" | "crashed" | "interrupted"
              - stdout: 文本输出(截断后,进 LLM 上下文)
              - emit_payloads: 结构化产物 list[dict](完整,走前端独立通道)

        Raises:
            KeyError: conversation_id 对应的 Kernel 不存在
        """
        kernel = self._kernels.get(conversation_id)
        if not kernel:
            raise KeyError(f"Kernel 不存在: {conversation_id[:8]}")

        async with kernel.lock:
            # 排队期间旧实例可能已被回收，禁止向新旧任一内核转派本次请求。
            if self._kernels.get(conversation_id) is not kernel:
                raise KeyError(f"Kernel 已更换: {conversation_id[:8]}")
            if not self._is_alive(kernel) or self._expired(kernel):
                await self._destroy_kernel(conversation_id)
                raise KeyError(f"Kernel 已失效: {conversation_id[:8]}")
            submitted = False

            async def send():
                nonlocal submitted
                if before_dispatch is not None:
                    await before_dispatch()
                # No task switch between the final check and stdin.write.
                submitted = True
                kernel.last_active = time.monotonic()
                return await self._send_and_recv(kernel, code, timeout, response_observer=response_observer)

            pending = asyncio.create_task(send())
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError:
                # Keep the caller's workspace lease until the worker acknowledges
                # interruption. Otherwise cancelled code can outlive the lock.
                from services.workspace_coordination import drain_file_task
                if not submitted:
                    pending.cancel()
                    await drain_file_task(pending)
                    raise

                async def settle():
                    if self._kernels.get(conversation_id) is kernel:
                        self.interrupt(conversation_id)
                    try:
                        await asyncio.wait_for(asyncio.shield(pending), timeout=5)
                    except Exception:
                        if self._kernels.get(conversation_id) is kernel:
                            await self._destroy_kernel(conversation_id)
                    finally:
                        if not pending.done():
                            pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                await drain_file_task(asyncio.create_task(settle()))
                raise
            finally:
                # 先收完执行或取消回执，再释放超龄实例，不能带到下一轮。
                if self._kernels.get(conversation_id) is kernel and self._expired(kernel):
                    await self._destroy_kernel(conversation_id)

    async def destroy(self, conversation_id: str) -> None:
        """销毁指定 Kernel"""
        await self._destroy_kernel(conversation_id)

    def interrupt(self, conversation_id: str) -> bool:
        """向 Kernel 发送 SIGINT 中断当前执行的代码。

        Kernel 进程保留，变量保留，下次 execute 立即可用。
        业界对标 Jupyter / ChatGPT Code Interpreter 的 interrupt kernel 行为。

        详见 docs/document/TECH_用户中断与恢复机制.md §M3 沙盒中断

        Returns:
            True = 成功发送 SIGINT
            False = kernel 不存在或已死
        """
        kernel = self._kernels.get(conversation_id)
        if not kernel or not self._is_alive(kernel):
            return False

        try:
            kernel.process.send_signal(signal.SIGINT)
            logger.info(
                "Kernel interrupt sent | conv=%s | pid=%s",
                conversation_id[:8], kernel.process.pid,
            )
            return True
        except (ProcessLookupError, OSError) as e:
            logger.warning(
                "Kernel interrupt failed | conv=%s | error=%s",
                conversation_id[:8], e,
            )
            return False

    # ── 内部方法 ──

    def _is_alive(self, kernel: Kernel) -> bool:
        """检查 Kernel 进程是否存活"""
        return kernel.process.returncode is None

    def _expired(self, kernel: Kernel) -> bool:
        return time.monotonic() - kernel.created_at >= self.MAX_LIFETIME

    async def _spawn_kernel(
        self,
        conversation_id: str,
        workspace_dir: str,
        staging_dir: str,
        output_dir: str,
        skills_dir: str = "",
    ) -> Kernel:
        """启动 Kernel 子进程"""
        from services.sandbox.functions import build_sandbox_environment

        loop = asyncio.get_running_loop()
        begin = loop.time()
        phase = "spawn"
        timings = {}
        process = None
        started = False
        try:
            cmd = self._build_command(workspace_dir, staging_dir, output_dir, skills_dir=skills_dir)

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # asyncio StreamReader 默认 64KB 行长度限制,plotly 完整 fig spec
                # (含 default template)+ stdout 截断 50KB 合并 JSON-Line 容易超 64KB
                # → readline() 抛 LimitOverrunError,整个 IPC 协议崩。
                # 提高到 10MB 容纳任意大小产物(emit_payloads 不计入 stdout 截断预算)。
                limit=10 * 1024 * 1024,
                cwd=self._backend_dir,
                env=build_sandbox_environment(),
                preexec_fn=self._pdeathsig_fn,
            )
            spawned = loop.time()
            timings[phase] = round((spawned - begin) * 1000)
            phase = "bootstrap"
            since = spawned
            deadline = spawned + self.READY_TIMEOUT

            # One absolute deadline. Progress can neither renew the lease nor
            # dispatch code. An older worker may return __ready__ directly.
            async with asyncio.timeout_at(deadline) as timer:
                frame = json.loads(await process.stdout.readline())
                if frame == {"id": "__startup__", "phase": "imports"}:
                    now = loop.time()
                    timings[phase] = round((now - since) * 1000)
                    since, phase = now, "imports"
                    timer.reschedule(deadline + self.COLD_START_GRACE)
                    if json.loads(await process.stdout.readline()) != {"id": "__startup__", "phase": "setup"}:
                        raise RuntimeError("Invalid kernel startup sequence")
                    now = loop.time()
                    timings[phase] = round((now - since) * 1000)
                    since, phase = now, "setup"
                    frame = json.loads(await process.stdout.readline())
                if not isinstance(frame, dict) or frame.get("id") != "__ready__" or frame.get("status") != "ok":
                    raise RuntimeError("Invalid kernel ready frame")
            started = True
            timings[phase] = round((loop.time() - since) * 1000)
            logger.info("Kernel ready | stage_ms=%s", timings)
        finally:
            if not started:
                logger.warning("Kernel startup stopped | stage=%s elapsed_ms=%d completed_ms=%s rc=%s",
                               phase, round((loop.time() - begin) * 1000), timings,
                               process.returncode if process else None)
                if process is not None:
                    await self._kill_process(process)

        kernel = Kernel(
            conversation_id=conversation_id,
            process=process,
            host_workspace=workspace_dir,
            host_staging=staging_dir,
            host_output=output_dir,
        )
        return kernel

    def _build_command(
        self, workspace_dir: str, staging_dir: str, output_dir: str,
        skills_dir: str = "",
    ) -> list:
        """构建启动命令（nsjail 或裸 python）

        nsjail 模式(prod):/workspace 整体 bind + /workspace/staging 覆盖 bind,
        AI 视角 cwd=/workspace,相对路径"staging/...","下载/..."自然解析。

        裸 python 模式(dev):无 nsjail 时,通过 symlink 让相对路径协议一致 ——
        workspace_dir/staging → staging_dir(会话级,不在 workspace 子目录里)
        workspace_dir/下载   → output_dir(若不在 workspace 下)
        """
        if self._nsjail_cfg and _NSJAIL_PATH:
            cmd = [
                _NSJAIL_PATH, "--config", self._nsjail_cfg,
                "-B", f"{workspace_dir}:/workspace",
                "-B", f"{staging_dir}:/workspace/staging",
            ]
            if skills_dir:
                cmd.extend(["-R", f"{skills_dir}:/skills"])
            cmd.extend([
                "--cwd", "/app",
                "--", "/venv/bin/python3", "-u",
                "-m", "services.sandbox.kernel_worker",
                "/workspace", "/workspace/staging", "/workspace/下载", "8000",
            ])
            cmd.extend(["/skills" if skills_dir else "", "--startup-progress"])
            return cmd

        # 裸 python 模式: symlink staging/下载 到 workspace 子目录,
        # 让 "staging/x.parquet" 这类相对路径在 dev/test 也能解析。
        self._ensure_workspace_symlinks(workspace_dir, staging_dir, output_dir)
        cmd = [
            sys.executable, "-u",
            "-m", "services.sandbox.kernel_worker",
            workspace_dir, staging_dir, output_dir, "8000",
        ]
        cmd.extend([skills_dir, "--startup-progress"])
        return cmd

    @staticmethod
    def _ensure_workspace_symlinks(
        workspace_dir: str, staging_dir: str, output_dir: str,
    ) -> None:
        """裸 python 模式专用:workspace 下建 staging/下载 软链,对齐相对路径协议。"""
        if not workspace_dir:
            return
        ws = Path(workspace_dir)
        ws.mkdir(parents=True, exist_ok=True)
        for name, target in (("staging", staging_dir), ("下载", output_dir)):
            if not target:
                continue
            link = ws / name
            tgt = Path(target)
            tgt.mkdir(parents=True, exist_ok=True)
            # 已存在(symlink/真实目录/文件)就跳过,不覆盖用户已有数据
            if link.is_symlink() or link.exists():
                continue
            try:
                link.symlink_to(tgt.resolve())
            except OSError:
                pass  # symlink 失败不阻断启动,kernel 仍可跑无文件路径的代码

    async def _send_and_recv(
        self, kernel: Kernel, code: str, timeout: float, *, response_observer=None,
    ) -> Tuple[str, str, list]:
        """发送代码并等待结果。

        返回 (status, stdout, emit_payloads):
          - status: ok / error / timeout / crashed / interrupted
          - stdout: 受截断的文本输出(进 LLM 上下文)
          - emit_payloads: 结构化产物 list[dict](独立通道,完整传输)
        """
        req_id = f"req_{int(time.monotonic() * 1000)}"
        if response_observer is not None:
            import uuid
            req_id='req_'+uuid.uuid4().hex
        request: dict = {"id": req_id, "code": code, "timeout": timeout}
        request_line = json.dumps(request, ensure_ascii=False) + "\n"

        try:
            session = kernel.next_session
            kernel.process.stdin.write(request_line.encode())
            kernel.next_session = "reused"
            await kernel.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return "error", "❌ Kernel 进程已断开，环境已重置", []

        # 等待响应（timeout + 缓冲时间）
        try:
            response_line = await asyncio.wait_for(
                kernel.process.stdout.readline(),
                timeout=timeout + 10,
            )
        except asyncio.TimeoutError:
            from services.sandbox.sandbox_constants import TIMEOUT_MESSAGE
            if self._kernels.get(kernel.conversation_id) is kernel:
                await self._destroy_kernel(kernel.conversation_id)
            return "timeout", TIMEOUT_MESSAGE.format(timeout=timeout), []

        if not response_line:
            # 读取 stderr 和 returncode 诊断崩溃原因
            diag = await self._diagnose_crash(kernel)
            logger.error("Kernel 崩溃 | conv=%s %s",
                         kernel.conversation_id[:8], diag)
            return "crashed", f"❌ Kernel 进程已退出，环境已重置\n原因: {diag}", []

        try:
            response = json.loads(response_line)
        except json.JSONDecodeError:
            return "error", f"❌ Kernel 返回无效 JSON: {response_line[:200]}", []

        if response_observer is not None:
            if (not isinstance(response,dict) or response.get('id')!=req_id
                or response.get('status') not in {'ok','error','timeout','interrupted'}
                or not isinstance(response.get('stdout'), str)
                or not isinstance(response.get('emit_payloads', []), list)
                or any(not isinstance(item, dict) for item in response.get('emit_payloads', []))):
                return 'error','❌ Kernel 回复无法与原代码调用核对',[]
            import hashlib
            detail = {}
            if 'private_error' in response:
                from services.sandbox.error_format import valid_private_error
                if (response['status'] != 'error' or response['stdout'] or response.get('emit_payloads') != []
                        or not valid_private_error(response['private_error'], code)):
                    return 'error', '无法核对单文件执行回执', []
                detail['private_error'] = response['private_error']
            response_observer({**detail, 'kernel_session':session,'request_id':req_id,'status':response['status'],
                'code_sha256':hashlib.sha256(code.encode()).hexdigest()})
        return (
            response.get("status", "error"),
            response.get("stdout", ""),
            response.get("emit_payloads", []),
        )

    @staticmethod
    async def _diagnose_crash(kernel: "Kernel") -> str:
        """读取已死亡 Kernel 的 stderr + returncode，返回诊断摘要"""
        parts: list[str] = []

        # returncode → 信号名
        rc = kernel.process.returncode
        if rc is not None:
            if rc < 0:
                try:
                    sig_name = signal.Signals(-rc).name
                except (ValueError, AttributeError):
                    sig_name = f"signal {-rc}"
                parts.append(f"被 {sig_name} 终止 (code={rc})")
            else:
                parts.append(f"exit code={rc}")

        # stderr 尾部（最多 500 字符，避免超长）
        try:
            stderr_bytes = await asyncio.wait_for(
                kernel.process.stderr.read(4096), timeout=2,
            )
            if stderr_bytes:
                stderr_tail = stderr_bytes.decode("utf-8", errors="replace").strip()
                if len(stderr_tail) > 500:
                    stderr_tail = "..." + stderr_tail[-500:]
                parts.append(f"stderr: {stderr_tail}")
        except (asyncio.TimeoutError, OSError):
            pass

        return " | ".join(parts) if parts else "未知原因（无 stderr、无 returncode）"

    @staticmethod
    async def _kill_process(process: asyncio.subprocess.Process) -> None:
        """启动取消、异常或关闭超时时，等待子进程真正退出再释放名额。"""
        if process.returncode is not None:
            return
        try:
            process.kill()
        except ProcessLookupError:
            pass
        waiter = asyncio.create_task(process.wait())
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            from services.workspace_coordination import drain_file_task
            await drain_file_task(waiter)
            raise

    async def _destroy_kernel(self, conversation_id: str) -> None:
        """安全销毁 Kernel"""
        kernel = self._kernels.pop(conversation_id, None)
        if not kernel:
            return

        self._retired[conversation_id] = None
        if len(self._retired) > 256:
            del self._retired[next(iter(self._retired))]
        self._reserved.add(conversation_id)
        try:
            if self._is_alive(kernel):
                try:
                    kernel.process.stdin.close()
                    await asyncio.wait_for(kernel.process.wait(), timeout=5)
                except (asyncio.TimeoutError, OSError):
                    pass
                finally:
                    await self._kill_process(kernel.process)
        finally:
            self._reserved.remove(conversation_id)

        logger.info("Kernel 已销毁 | conv=%s lifetime=%.0fs",
                    conversation_id[:8], time.monotonic() - kernel.created_at)

    async def _evict_idle(self) -> bool:
        """驱逐最久空闲的 Kernel，返回是否成功"""
        idle = (kernel for kernel in self._kernels.values() if not kernel.lock.locked())
        oldest = min(idle, key=lambda kernel: kernel.last_active, default=None)
        if oldest is None:
            return False
        await self._destroy_kernel(oldest.conversation_id)
        return True

    async def _cleanup_loop(self) -> None:
        """定时清理空闲和超龄 Kernel"""
        while self._started:
            try:
                await asyncio.sleep(self.CLEANUP_INTERVAL)
                await self._cleanup_idle()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("KernelManager cleanup 异常 | error=%s", e)

    async def _cleanup_idle(self) -> None:
        """清理空闲和超龄 Kernel"""
        for conv_id, kernel in list(self._kernels.items()):
            # 等上一进程退出期间，其他会话可能已经重建或开始执行。
            if self._kernels.get(conv_id) is not kernel or kernel.lock.locked():
                continue
            if not self._is_alive(kernel):
                reason = "dead"
            elif time.monotonic() - kernel.last_active > self.IDLE_TIMEOUT:
                reason = "idle"
            elif self._expired(kernel):
                reason = "expired"
            else:
                continue
            await self._destroy_kernel(conv_id)
            logger.info("Kernel 自动回收 | conv=%s reason=%s active=%d",
                        conv_id[:8], reason, len(self._kernels))
