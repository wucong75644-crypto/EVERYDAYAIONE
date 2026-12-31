"""Actor invocation adapter; preserves the existing ledger states and fencing."""

import asyncio
from contextlib import AsyncExitStack

from services.tools.result import ToolResult, UncertainToolInvocationError
from services.tools.spec import thaw


class ActorToolLifecycle:
    def __init__(self, handler, context, *, recovery_only=False):
        self.handler = handler
        self.store = getattr(handler, "_actor_invocation_store", None)
        self.context = context
        self.call = None
        self.recovery_only = recovery_only

    def _enabled(self, decision):
        h = self.handler
        record_required = decision.replay_requirement == "record_required"
        actor = getattr(h, "_actor_enabled", False) is True
        if record_required and getattr(h, "_actor_runtime", None) is not None and not actor:
            raise PermissionError("MCP_ACTOR_INVOCATION_REQUIRED")
        if record_required and actor and (self.store is None
                or not getattr(h, "_actor_turn_id", None) or not getattr(h, "_actor_execution_token", None)):
            raise PermissionError("MCP_ACTOR_INVOCATION_REQUIRED")
        # Preserve existing invocation qualification, including restore_file.
        return ((decision.risk_level != "safe" or record_required) and self.store is not None
                and getattr(h, "_actor_enabled", False) is True
                and bool(getattr(h, "_actor_turn_id", None))
                and bool(getattr(h, "_actor_execution_token", None)))

    def needs_replay(self, decision):
        return self.recovery_only or self._enabled(decision)

    async def replay(self, call, context, decision):
        row = await self.lookup(call, context, decision)
        return await self.replay_record(row, call, context, decision)

    async def lookup(self, call, context, decision):
        if not self._enabled(decision):
            if self.recovery_only:
                raise UncertainToolInvocationError('ACTOR_RECOVERY_UNRECORDED_EFFECT')
            return None
        return await asyncio.to_thread(
            self.store.lookup, task_id=context.task_id, conversation_id=context.conversation_id,
            turn_id=self.handler._actor_turn_id, tool_call_id=call.call_id,
        )

    async def replay_record(self, row, call, context, decision):
        from services.tool_invocation_store import hash_tool_arguments
        if not row:
            if self.recovery_only:
                raise UncertainToolInvocationError('ACTOR_RECOVERY_UNRECORDED_EFFECT')
            return None
        if row["tool_name"] != call.name or row["args_hash"] != hash_tool_arguments(thaw(call.arguments)):
            raise PermissionError("ACTOR_TOOL_INVOCATION_ARGUMENT_MISMATCH")
        if row["status"] == "succeeded":
            return self._replayed(row.get("result"), call, context, decision)
        if row["status"] == "running":
            # Preserve stale-call sealing with the current fencing token. This
            # updates an existing invocation; no fresh business call is begun.
            await asyncio.to_thread(
                self.store.mark_stale, task_id=context.task_id,
                turn_id=self.handler._actor_turn_id, tool_call_id=call.call_id,
                execution_token=self.handler._actor_execution_token,
            )
        error_type = UncertainToolInvocationError if row["status"] in {"running", "in_progress", "uncertain"} else PermissionError
        raise error_type("ACTOR_TOOL_INVOCATION_" + row["status"].upper())

    @staticmethod
    def _replayed(payload, call, context, decision, *, operation=None):
        from services.tools.result_payload import check_result_origin, restore_result
        from services.tools.runtime_context import check_result_resources
        if call.name == "code_execute":
            from services.sandbox.workspace_scope import full_workspace
            if not full_workspace(context):
                raise PermissionError("TASK_SANDBOX_RESULT_SCOPE_DENIED")
        check_result_resources(context, payload)
        result = restore_result(payload, call=call, context=context, decision=decision)
        # A new turn may request the same fenced effect under a new call ID.
        # Qualify the producer against the locked operation, not this consumer.
        if operation is not None:
            from dataclasses import replace
            from services.tools import ToolCall
            source = ToolCall(operation.invocation_id, call.name, thaw(call.arguments))
            check_result_origin(result, source, replace(context, task_id=str(operation.owner_task_id)))
        else:
            check_result_origin(result, call, context)
        if result.execution.status == "uncertain":
            raise UncertainToolInvocationError("ACTOR_TOOL_INVOCATION_UNCERTAIN")
        if result.execution.cancelled:
            raise asyncio.CancelledError()
        if result.execution.status != "succeeded":
            raise PermissionError("ACTOR_TOOL_INVOCATION_RESULT_NOT_COMPLETED")
        return result.reused(call=call, context=context, decision=decision, replayed=True)

    async def begin(self, call, context, decision):
        if not self._enabled(decision):
            return None
        from services.tool_invocation_store import DatabaseToolInvocationStore

        if getattr(context, "task_deadline", None) is None or not isinstance(self.store, DatabaseToolInvocationStore):
            invocation = await self.reserve(call, context)
            self.check_task_lifetime(context)
            return self.resolve_reservation(invocation, call, context, decision)

        # Keep stale reconciliation independent. Only a new, undispatched
        # Actor reservation can be withdrawn on a failed commit-window check.
        self.store = self.store.for_task(self.handler._actor_runtime.task_execution_state)
        async with AsyncExitStack() as stack:
            def check():
                self.check_task_lifetime(context)

            async def before_begin():
                check()
                scoped, _ = await stack.enter_async_context(self.store.transaction(check))
                check()
                return scoped

            invocation = await self.reserve(call, context, before_begin=before_begin)
            return self.resolve_reservation(invocation, call, context, decision)

    @staticmethod
    def check_task_lifetime(context):
        if getattr(context, "task_deadline", None) is not None:
            from services.tools.execution import ToolExecutionService
            ToolExecutionService.check_lifetime(context, context.task_deadline)

    async def reserve(self, call, context, *, before_begin=None):
        from services.handlers.chat_tool_mixin import ChatToolMixin
        return await ChatToolMixin._begin_actor_tool_invocation(
            self.handler, store=self.store, task_id=context.task_id,
            conversation_id=context.conversation_id, tool_call_id=call.call_id,
            tool_name=call.name, args=thaw(call.arguments), before_begin=before_begin,
        )

    def resolve_reservation(self, invocation, call, context, decision):
        if not invocation:
            raise PermissionError("ACTOR_TOOL_INVOCATION_UNAVAILABLE")
        outcome = invocation.get("outcome")
        if outcome == "replay":
            return self._replayed(invocation.get("result"), call, context, decision)
        if outcome != "execute":
            error_type = UncertainToolInvocationError if outcome in {"running", "in_progress", "uncertain"} else PermissionError
            raise error_type("ACTOR_TOOL_INVOCATION_" + str(outcome).upper())
        self.call = call
        return None

    async def complete(self, result):
        if self.call is None or not result.execution.handler_started:
            return
        from services.handlers.chat_tool_mixin import ChatToolMixin
        from loguru import logger
        error = result.exception
        try:
            await ChatToolMixin._complete_actor_tool_invocation(
                self.handler, store=self.store, task_id=self.context.task_id,
                turn_id=self.handler._actor_turn_id, tool_call_id=self.call.call_id,
                status="uncertain" if error else "succeeded",
                result=result,
                error_message=result.public_failure(model=True) if error else "",
            )
        except Exception as exc:
            # A failed completion write leaves the existing running/uncertain
            # recovery guard in charge. Never turn delivery failure into retry IO.
            logger.warning(f"actor_tool_completion_write_failed | error={type(exc).__name__}")
