"""Policy-enforced entrypoint shared by production and compatibility callers.

One service per request/execution scope. Trusted callers supply refreshed Context,
normalized/resolved arguments and authenticated confirmation receipts. They also
own executor/context identity pairing, deadlines, invocation storage and delivery.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace

from .feedback import BudgetExhausted, DuplicateInvocation, LeaseExpired
from .context import ToolContext
from .dispatcher import ToolDispatcher
from .policy import ConfirmationBinding, ToolCall, ToolConfirmation, ToolPolicy
from .registry import ToolRegistry
from .result import ToolResult


def completion_result(original: ToolResult, reported: ToolResult | None) -> ToolResult:
    """A trusted lifecycle may refine this receipt, never substitute another call."""
    # Existing observer hooks can return unrelated acknowledgements.
    if not isinstance(reported, ToolResult) or reported is original:
        return original
    if (not original.receipt_id
            or reported.receipt_id != original.receipt_id
            or reported.decision is not original.decision or reported.execution is not original.execution):
        from services.conversation_state import ConversationStopRequested
        raise ConversationStopRequested("tool_completion_receipt_mismatch")
    return reported


class _AdmissionDenied(Exception):
    """Roll back a reservation before delivering a denial."""


class ToolExecutionService:
    def __init__(self, registry: ToolRegistry, dispatcher: ToolDispatcher) -> None:
        self.registry = registry
        self.policy = ToolPolicy(registry)
        self.dispatcher = dispatcher
        self._consumed: dict[tuple, ConfirmationBinding | None] = {}

    @staticmethod
    def _invocation_key(call: ToolCall, context: ToolContext) -> tuple:
        return (context.actor_user_id, context.workspace_owner_id, context.org_id,
                context.conversation_id, context.task_id, call.call_id)

    def is_reserved(self, call: ToolCall, context: ToolContext, binding: ConfirmationBinding) -> bool:
        return self._consumed.get(self._invocation_key(call, context)) == binding

    @staticmethod
    def _check_cancelled(context: ToolContext) -> None:
        if context.cancellation is not None and context.cancellation.is_set():
            raise asyncio.CancelledError()
        check = getattr(context, 'check_input', None)
        if check is not None:
            check()

    @classmethod
    def check_lifetime(cls, context, deadline=None):
        cls._check_cancelled(context)
        if context.budget is not None and context.budget.remaining <= 0:
            raise BudgetExhausted("tool_budget_exhausted")
        if deadline is not None and time.monotonic() >= deadline:
            raise LeaseExpired("task_lease_expired")

    async def admit_invocation(self, call, admission):
        """Decide on the locked facts before resolving any ledger or cache result."""
        try:
            async with admission as (context, resolve):
                self._check_cancelled(context)
                decision = self.policy.decide(call.name, context, call.arguments)
                if decision.outcome != "allow":
                    raise _AdmissionDenied
                result = await resolve(decision)
                self._check_cancelled(context)
        except _AdmissionDenied:
            result = ToolResult.not_executed(call=call, context=context, decision=decision)
        return context, decision, result

    async def execute(
        self, call: ToolCall, context: ToolContext, *, confirmation: ToolConfirmation | None = None,
        validate: Callable[[], None] | None = None, before_dispatch=None, on_result=None, invocation_admission=None,
    ) -> ToolResult:
        """Policy denial/pending/ordinary exceptions become envelopes; cancellation propagates.

        No confirmation UI is driven here. Pending calls can be resubmitted after
        an authenticated response with current context; dispatched IDs cannot be
        resubmitted in this service, even after an exception/cancellation.
        """
        if invocation_admission is not None and before_dispatch is not None:
            raise ValueError("Conflicting invocation lifecycles")
        context = replace(context, call_id=call.call_id)
        self._check_cancelled(context)
        decision = self.policy.decide(call.name, context, call.arguments, confirmation=confirmation)
        if decision.outcome != "allow":
            result = ToolResult.not_executed(call=call, context=context, decision=decision)
            from .mcp_audit import decorate_result
            return decorate_result(result, self.registry.get(call.name))
        self._check_cancelled(context)
        # Runtime may defer synchronous model validation until current policy
        # allows the call. A rejected input must leave its ID available.
        if validate is not None:
            try:
                validate()
            except Exception as error:
                return ToolResult.from_exception(error, call=call, context=context,
                                                 decision=decision, handler_started=False)
        if call.name == "generate_image" and context.entrypoint == "model":
            from .argument_validation import validate_model_image_arguments
            try:
                validate_model_image_arguments(self.registry.get(call.name), call.arguments)
            except ValueError as error:
                return ToolResult.from_exception(error, call=call, context=context,
                                                 decision=decision, handler_started=False)
        if call.name == "plan_ecommerce_images" and context.entrypoint == "model":
            from services.agent.image.ecommerce_planner.arguments import validate_planner_arguments
            try:
                validate_planner_arguments(self.registry.require(call.name), call.arguments)
            except ValueError as error:
                return ToolResult.from_exception(error, call=call, context=context,
                    decision=decision, handler_started=False)
        key = self._invocation_key(call, context)
        if key in self._consumed:
            return ToolResult.from_exception(
                DuplicateInvocation(f"Tool call already dispatched: {call.call_id}"),
                call=call, context=context, decision=decision, handler_started=False,
            )
        # Reserve before the first await. Keep only the binding for deduplication,
        # never an approval that a subsequent dispatch could present.
        self._consumed[key] = decision.confirmation_binding
        started = time.monotonic()
        # Trusted runtime hooks own the existing cache/invocation lifecycle.
        # They run only after the canonical Policy, never on rejection.
        reused = None
        if invocation_admission is not None:
            context, decision, reused = await self.admit_invocation(call, invocation_admission(call, context))
        elif before_dispatch is not None:
            reused = await before_dispatch(call, context, decision)
        self._check_cancelled(context)
        if reused is not None:
            from .mcp_audit import decorate_result
            return decorate_result(reused, self.registry.get(call.name))
        approved = self.dispatcher._approve(call, self.registry.require(call.name), decision)
        try:
            raw = await self.dispatcher.dispatch(approved)
        except asyncio.CancelledError as error:
            # wait_for keeps this exception as TimeoutError.__cause__. Carry the
            # actual dispatch state to the timeout consumer, while cancellation
            # itself still propagates and the ledger's running guard stays intact.
            error.tool_result = ToolResult.from_exception(
                error, call=call, context=context, decision=decision,
                handler_started=approved.state.handler_started,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as error:
            from services.conversation_state import ConversationPauseRequested
            if isinstance(error, ConversationPauseRequested):
                raise
            result = ToolResult.from_exception(
                error, call=call, context=context, decision=decision,
                handler_started=approved.state.handler_started,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        else:
            result = ToolResult.wrap(raw, call=call, context=context, decision=decision,
                                     elapsed_ms=int((time.monotonic() - started) * 1000))
        from .mcp_audit import decorate_result
        result = decorate_result(result, self.registry.get(call.name))
        if on_result is not None:
            result = completion_result(result, await on_result(result))
        return result

    async def execute_legacy(self, call: ToolCall, context: ToolContext, **kwargs):
        """Compatibility exit for block 04: original return types / raised exceptions."""
        return (await self.execute(call, context, **kwargs)).to_legacy()
