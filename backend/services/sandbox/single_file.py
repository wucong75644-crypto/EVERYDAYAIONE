"""Execute one operation against one immutable, service-authorized workspace original."""
from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
import time
from threading import Event
from types import SimpleNamespace

from core.config import get_settings
from services.agent.agent_result import AgentResult
from services.tools.resource_access import ResourceAccessBoundary
from services.workspace_coordination import drain_file_task, workspace_lock
from .executor import execution_metadata, failure_result
from .error_format import valid_private_error
from .kernel_manager import get_kernel_manager
from .single_file_jail import isolation_ready, isolated, private_run, stage
from .validators import validate_code


@dataclass(frozen=True, repr=False)
class SingleFileKernel:
    boundary: ResourceAccessBoundary
    root: Path
    sha256: str
    verify: Callable[[], Awaitable[bool]]
    claim: Callable[[str], Awaitable[bool]]
    version: tuple[int, ...]

    def check_local(self):
        settings = get_settings()
        if (not settings.sandbox_enabled or not settings.file_workspace_enabled
                or self.boundary.unavailable_reason or self.boundary.expires_at is None
                or len(self.boundary.rules) != 1 or not isolation_ready()):
            raise PermissionError
        rule = self.boundary.rules[0]
        if (rule.actions != ("read",) or rule.directories or len(rule.paths) != 1
                or rule.paths[0] == "." or len(self.sha256) != 64):
            raise PermissionError
        return rule.paths[0]

    async def _verify(self):
        self.check_local()
        if await asyncio.wait_for(self.verify(), timeout=2) is not True:
            raise PermissionError
        self.check_local()

    async def _watch(self):
        while True:
            await asyncio.sleep(0.25)
            await self._verify()

    async def _run(self, code, call_id, state, manager, run, settings):
        relative = self.check_local()
        async with workspace_lock(self.root, check=self.check_local):
            await self._verify()
            stop = Event()
            copying = asyncio.create_task(asyncio.to_thread(
                stage, run, Path(self.root), relative, self.sha256, self.version, stop))
            try:
                await asyncio.shield(copying)
            except asyncio.CancelledError:
                stop.set()
                await drain_file_task(copying)
                raise
            await self._verify()
        # Claim the existing operation before starting an isolated process.
        if await self.claim(call_id) is not True:
            raise PermissionError
        await self._verify()
        async with isolated(manager, run, settings.sandbox_max_result_chars,
                            settings.sandbox_timeout, relative, self.sha256) as worker:
            await self._verify()
            state._code_submitted = True
            status, text, payloads = await manager._send_and_recv(
                worker, code, settings.sandbox_timeout,
                response_observer=lambda reply: setattr(state, "_kernel_reply", reply))
        await self._verify()
        if (payloads or not state._kernel_reply or status not in ("ok", "error")
                or status != state._kernel_reply.get("status")):
            raise RuntimeError
        return text if status == "ok" else None

    async def _monitored(self, code, call_id, state, manager, run, settings):
        work = asyncio.create_task(self._run(code, call_id, state, manager, run, settings))
        watch = asyncio.create_task(self._watch())
        try:
            done, _ = await asyncio.wait((work, watch), return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                watch.result()
                raise PermissionError
            return work.result()
        finally:
            for task in (work, watch):
                task.cancel()
            for task in (work, watch):
                await drain_file_task(task)

    async def execute(self, code: str, call_id: str) -> AgentResult:
        state = SimpleNamespace(_code_submitted=False, _kernel_reply=None)
        if not isinstance(code, str):
            code = ""
        try:
            settings = get_settings()
            self.check_local()
            if not call_id or not isinstance(call_id, str) or validate_code(code):
                return failure_result(execution_metadata(code, managed_task=True, executor=state, failed=True),
                                      rejection="TOOL_ARGUMENTS_INVALID")
            # Match the worker's synchronous execution contract before claiming the operation.
            async_node = next((node for node in ast.walk(ast.parse(code))
                               if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith))), None)
            if async_node is not None:
                metadata = execution_metadata(code, managed_task=True, executor=state, failed=True)
                metadata['unsupported_async_line'] = async_node.lineno
                return failure_result(metadata, rejection="TOOL_ARGUMENTS_INVALID")
            manager = get_kernel_manager()
            if len(manager._kernels) + len(manager._reserved) >= manager.MAX_KERNELS:
                raise PermissionError
            with private_run() as run:
                manager._reserved.add(run.name)
                manager._isolated_runs.add(asyncio.current_task())
                try:
                    remaining = min(settings.sandbox_timeout, self.boundary.expires_at - time.time())
                    async with asyncio.timeout(remaining):
                        text = await self._monitored(code, call_id, state, manager, run, settings)
                finally:
                    manager._reserved.discard(run.name)
                    manager._isolated_runs.discard(asyncio.current_task())
            await self._verify()
            metadata = execution_metadata(code, managed_task=True, executor=state)
            if metadata["code_execution"]["phase"] != "finished":
                return failure_result(execution_metadata(code, managed_task=True, executor=state, failed=True))
            if state._kernel_reply["status"] == "error":
                # Only a bound kernel response after all authorization checks is public.
                # Never pass stderr, stdout or a user-controlled exception string.
                detail = state._kernel_reply.get("private_error")
                if not valid_private_error(detail, code):
                    return failure_result(execution_metadata(code, managed_task=True, executor=state, failed=True))
                metadata.update(submission_state="failed", verified_kernel_error=True, private_error=detail)
                return failure_result(metadata)
            return AgentResult(summary=text or "代码执行完成，无文字输出。", metadata=metadata)
        except Exception as error:
            metadata = execution_metadata(code, managed_task=True, executor=state, failed=True)
            return failure_result(metadata, error)
