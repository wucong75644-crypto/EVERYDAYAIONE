"""Scheduled MCP evidence belongs to one run, independent of message compaction."""
import asyncio
import json
import time

from services.agent.loop_hooks import LoopHook
from services.tool_invocation_store import hash_tool_arguments
from services.tools import mcp_grants
from services.tools.mcp_read_result import verify_read_result
from services.tools.result import ToolResult


class ScheduledAccessLost(PermissionError):
    def __init__(self):
        super().__init__("SCHEDULED_MCP_ACCESS_LOST")


class ManagedStream(LoopHook):
    retain_on_steer = True

    def __init__(self, db, context, specs, *, runtime=None):
        self.db = db
        self.context = context
        self.runtime = runtime
        self.bindings = {s.name: s.managed_read for s in specs if getattr(s, "managed_read", None)}
        self.expiry = float("inf")
        self.stopped = False

    def _deny(self):
        self.stopped = True
        raise ScheduledAccessLost() from None

    def _check_run(self):
        if self.stopped or time.time() >= self.expiry:
            self._deny()

    async def on_tool_end(self, ctx, tool_name, args, result, status, elapsed_ms, is_cached,
                          is_truncated, tool_call_id, **kwargs):
        binding = self.bindings.get(tool_name)
        if not binding:
            return
        if not isinstance(result, ToolResult) or result.kind != "agent":
            if getattr(getattr(result, "exception", None), "code", None) == "MCP_AUTH_FAILED":
                self._deny()
            return
        if not verify_read_result(result.raw, binding=binding, context=self.context,
                                  call_id=tool_call_id, arguments_hash=hash_tool_arguments(args)):
            self._deny()
        # Retain the strictest bound even if the loop drops the original result.
        for ref in json.loads(result.raw.summary).get("resources", []):
            self.expiry = min(self.expiry, ref["expires_at"])

    def _authorize(self):
        for binding in self.bindings.values():
            if not mcp_grants.personal_read_scope(self.context, binding):
                self._deny()
            mcp_grants.read_access(self.db, binding)

    async def check(self):
        self._check_run()
        try:
            if self.runtime is not None:
                current = self.runtime.context()
                if (current.task_id, current.conversation_id) != (self.context.task_id, self.context.conversation_id):
                    self._deny()
                for name, binding in self.bindings.items():
                    registry = self.runtime.registry
                    if (getattr(registry.get(name), "managed_read", None) != binding
                            or not registry.check_access(name, current, policy=self.runtime.policy).allowed):
                        self._deny()
            await asyncio.to_thread(self._authorize)
        except asyncio.CancelledError:
            self.stopped = True
            raise
        except Exception:
            self._deny()
        self._check_run()

    async def prepare_stream(self, session, outgoing):
        await self.check()
        return outgoing
