"""Host-only dispatch guards for one ToolLoop request, including resumed messages."""
from __future__ import annotations

from dataclasses import dataclass, field

from services.handlers.chat.tool_argument_repairs import LIMIT, exhausted_rejection

from services.agent.stop_policy import (
    FailureTracker, NOT_SENT, unresolved, ResultClass, StopDecision, classify_tool_result, evaluate, requires_reconciliation,
)
from services.tools.argument_validation import batch_fingerprint, decode_tool_arguments
from services.tools.result import ToolResult


def hard_stop(result):
    if not isinstance(result, ToolResult):
        return False
    error = result.error
    return (
        result.execution.cancelled or result.status == "cancelled"
        or (error is not None and (
            error.category in {"task", "budget", "cancelled"}
            or error.kind in {"TOOL_PERMISSION_DENIED", "TASK_SUBMISSION_BLOCKED", "replay_resource_scope_mismatch",
                              "RESOURCE_AUTHORIZATION_EXPIRED", "RESOURCE_AUTHORIZATION_UNAVAILABLE"}
        ))
    )


def expired(runtime, budget):
    event = getattr(runtime.executor, "cancellation_event", None)
    if event is not None and event.is_set() is True:
        return "cancelled"
    for limit in (budget, getattr(runtime.executor, "execution_budget", None)):
        if limit is None:
            continue
        remaining = getattr(limit, "remaining", None)
        if isinstance(remaining, (int, float)) and remaining <= 0:
            return "wall_timeout"
        if getattr(limit, "stop_reason", None) in ("max_turns", "wall_timeout"):
            return limit.stop_reason
    return ""


def target(call, runtime, proposal=None):
    """Delegate identity and alias semantics to the tool definition."""
    from services.tools.policy import _digest

    spec = runtime.registry.get(call["name"])
    try:
        args = decode_tool_arguments(call.get("arguments"), proposal=proposal, call=call)
    except (TypeError, ValueError, RecursionError):
        return None
    ref = spec.operation_target(args) if spec and isinstance(args, dict) else None
    return (_digest(ref[0]), ref[1]) if ref else None


def authority(runtime):
    """Watch mutable host boundaries without granting or refreshing permissions."""
    from services.tools.spec import freeze

    owner = runtime.executor
    allowed = getattr(owner, "allowed_tool_names", None)
    return (owner.user_id, owner.org_id, owner.task_id, owner.permission_mode,
            None if allowed is None else frozenset(allowed), freeze(owner.tool_policy_snapshot))


def write_like(spec, args):
    from services.tools.action_rules import resolve_action

    if not spec:
        return True
    action = resolve_action(spec, args)
    return bool(action.derived_effects or action.denied_reason or action.operation not in {"read", "analysis"}
                or action.risk_level != "safe")


@dataclass
class LoopScope:
    tracker: FailureTracker = field(default_factory=FailureTracker)
    pending: set[tuple[str, str | None]] = field(default_factory=set)
    completed: set[tuple[str, str, str | None]] = field(default_factory=set)
    blocked: set[str] = field(default_factory=set)
    writes: set[str] = field(default_factory=set)
    barred: set[str] = field(default_factory=set)
    stopped: str = ""
    bound: tuple | None = None
    rejections: dict[str, int] = field(default_factory=dict)
    proposal: object = field(default=None, repr=False)
    observations: tuple = ()

    @classmethod
    def restore(cls, messages, runtime):
        scope = cls(bound=authority(runtime))
        proposals = {}
        for message in messages:
            if message.get("role") == "assistant":
                proposals = {tc["id"]: tc["function"] for tc in message.get("tool_calls") or []
                             if "id" in tc and "function" in tc}
            if message.get("role") != "tool":
                continue
            guard = message.get("_loop_guard") or {}
            # Old host receipts may predate the loop guard. Never parse tool prose.
            facts = message.get("_business_facts") or {}
            original = proposals.get(message.get("tool_call_id"))
            if not guard and original and facts:
                try:
                    args = decode_tool_arguments(original.get("arguments"))
                    may_write = write_like(runtime.registry.get(original["name"]), args)
                except (TypeError, ValueError, RecursionError):
                    may_write = True
                if unresolved(facts, may_write=may_write):
                    scope.remember_pending(original, runtime)
                    scope.blocked.add(message["tool_call_id"])
                elif (may_write and facts.get("dispatch") in ("started", "cached", "replayed")
                      and facts.get("business_status") in ("success", "empty")):
                    scope.remember_write(original, runtime)
                elif facts.get("business_status") in {"unknown", "error", "timeout", "not_started"}:
                    scope.blocked.add(message["tool_call_id"])
            if guard.get("rejected"):
                name = guard["rejected"]
                scope.rejections[name] = min(LIMIT, scope.rejections.get(name, 0) + 1)
            if guard.get("input_changed"):
                scope.rejections.clear()
            if guard.get("pending"):
                if original and guard["pending"] == batch_fingerprint([original]):
                    scope.remember_pending(original, runtime)
                else:
                    scope.stopped = "execution_unavailable"
            if guard.get("write"):
                if original and guard["write"] == batch_fingerprint([original]):
                    scope.remember_write(original, runtime)
                else:
                    scope.stopped = "execution_unavailable"
            if guard.get("barred"):
                scope.barred.add(guard["barred"])
            if guard.get("failure"):
                scope.tracker.record_attempt(guard["failure"])
                scope.tracker.consecutive_failures += 1
            if guard.get("blocked"):
                scope.blocked.add(message["tool_call_id"])
            if guard.get("stopped"):
                scope.stopped = guard["stopped"]
        return scope

    def check(self, runtime, budget):
        if self.bound is not None and authority(runtime) != self.bound:
            self.stopped = "execution_unavailable"
        self.stopped = self.stopped or expired(runtime, budget)
        return self.stopped

    def remember_pending(self, call, runtime):
        ref = target(call, runtime, self.proposal)
        self.pending.add((call["name"], ref[1] if ref else None))

    def remember_write(self, call, runtime):
        ref = target(call, runtime, self.proposal)
        if ref:
            # A later applied change supersedes the previous state of that
            # target. A pending receipt never releases an earlier barrier.
            spec = runtime.registry.get(call["name"])
            if ref[1]:
                self.completed = {item for item in self.completed
                                  if item[0] != call["name"] or not item[2] or not spec.targets_overlap(item[2], ref[1])}
            self.completed.add((call["name"], *ref))
        else:
            self.writes.add(batch_fingerprint([call], proposal=self.proposal))

    def awaiting(self, call, runtime):
        ref = target(call, runtime, self.proposal)
        name = call["name"]
        spec = runtime.registry.get(name)
        if any(name == prior and (not spec or spec.pending_targets_overlap(key, ref[1] if ref else None))
               for prior, key in self.pending):
            return True
        return bool(ref and any(name == prior and ref[0] == action and spec.targets_overlap(ref[1], key)
                                for prior, action, key in self.completed))

    def observe(self, call, result, status, runtime):
        """Update barriers before the next batch. Only host facts travel across a pause."""
        guard = {}
        if hard_stop(result):
            self.stopped = guard["stopped"] = (
                "resource_access_blocked" if result.error and result.error.kind in {
                    "RESOURCE_AUTHORIZATION_EXPIRED", "RESOURCE_AUTHORIZATION_UNAVAILABLE",
                } else "execution_unavailable"
            )
        if isinstance(result, ToolResult) and result.error and (
            result.error.retryable is False or result.error.kind == "RESOURCE_ACTION_DENIED"
        ):
            guard["barred"] = batch_fingerprint([call], proposal=self.proposal)
        if status != "success" or requires_reconciliation(result):
            self.blocked.add(call["id"])
            guard["blocked"] = True
        if requires_reconciliation(result) or (not isinstance(result, ToolResult) and status == "error"):
            self.remember_pending(call, runtime)
            guard["pending"] = batch_fingerprint([call], proposal=self.proposal)
        elif isinstance(result, ToolResult) and result.decision.operation not in {"read", "analysis"} and (
            result.execution.handler_started and result.business_facts().get("submission_state") not in NOT_SENT
        ):
            self.remember_write(call, runtime)
            guard["write"] = batch_fingerprint([call], proposal=self.proposal)
        return guard

    def record_progress(self, calls, records, offer, recent_calls):
        """A changing live read may restart the no-progress window, never a budget."""
        from services.handlers.chat import tool_progress

        # The host consumes a steer after dispatch. Its original receipts stay
        # paired, but none of that sample measures progress for the new input.
        if not recent_calls:
            self.observations = ()
            return
        evidence = []
        for call in calls:
            result, status = records[call["id"]]
            if (status != "success" or not isinstance(result, ToolResult)
                    or result.audit.get("tool_call_id") != call["id"]
                    or result.audit.get("tool_name") != call["name"]
                    or result.decision.outcome != "allow" or result.decision.operation != "read"
                    or result.decision.risk_level != "safe" or not result.execution.handler_started
                    or result.execution.cached or result.execution.replayed
                    or result.execution.status != "succeeded" or result.execution.cancelled):
                self.observations = ()
                return
            facts = result.business_facts()
            if facts["business_status"] not in {"success", "empty", "partial"}:
                self.observations = ()
                return
            # Exclude transport IDs, audit time, diagnostics and per-attempt
            # source refs. Only the effective read version and business data vary.
            page = result.metadata.get("pagination")
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            evidence.append([result.resource_revision, facts["business_status"], facts["coverage"],
                             facts.get("has_more"), result.metadata.get("next_cursor") or cursor,
                             getattr(result.raw, "_observation_revision", None), getattr(result.raw, "data", None)])
        row = tool_progress.observation(None, offer, recent_calls[-1], evidence)
        self.observations = tool_progress.extend(self.observations, row) if row else ()
        if len(self.observations) == 1:
            recent_calls[:] = recent_calls[-1:]

    def assess(self, runtime, completed, records, replies, originals, config, remaining, invalid):
        """Evaluate failures individually, after all results are paired in proposal order."""
        from services.handlers.chat.failure_scope import independent_failures

        rows, rejected = [], set()
        for call in completed:
            result, status = records[call["id"]]
            if status == "not_dispatched":
                rejected.add(call["id"])
            rows.append((call, result, status != "success", None))
        # A returned business error from a safe read can isolate the *other*
        # observations. This gives no retry permission to the failed request.
        from services.tools.resource_access import ResourceAccessError

        # A handler can report an action-only denial after starting the read.
        # The runtime still verifies the live failure key before clearing it.
        held = {
            call["id"] for call, result, _, _ in rows
            if isinstance(result, ToolResult) and not hard_stop(result)
            and (requires_reconciliation(result) or (
                result.decision.operation == "read" and result.decision.risk_level == "safe"
                and isinstance(result.exception, ResourceAccessError)
                and result.exception.code == "RESOURCE_ACTION_DENIED"
                and not result.execution.cancelled
            ))
            and result.audit.get("tool_call_id") == call["id"] and result.audit.get("tool_name") == call["name"]
            and not (result.execution.cached or result.execution.replayed)
        }
        local = independent_failures(rows, rejected | held, self.proposal, originals, returned_read_errors=True)
        if local and not self.stopped:
            runtime.consume_action_stop([
                result.exception for call, result, _, _ in rows
                if call["id"] in local and isinstance(result, ToolResult)
            ])
        failures = []
        exhausted = {action for action in invalid.values() if self.rejections.get(action, 0) >= LIMIT}
        charged = set()
        for call, result, _, _ in rows:
            key = call["id"]
            status = records[key][1]
            if status == "not_dispatched":
                # Waiting, authority, missing offers and duplicate guards do not
                # consume the correction allowance of an unrelated action.
                action = invalid.get(key)
                if action is not None and action not in charged:
                    charged.add(action)
                    self.rejections[action] = min(LIMIT, self.rejections.get(action, 0) + 1)
                    replies[key].setdefault("_loop_guard", {}).update(blocked=True, rejected=action)
                if action and self.rejections[action] >= LIMIT:
                    replies[key]["content"] = exhausted_rejection(replies[key]["content"])
                continue
            rc = classify_tool_result(result, status)
            if rc == ResultClass.SUCCESS:
                continue
            if barred := replies[key].get("_loop_guard", {}).get("barred"):
                self.barred.add(barred)
            # A failed item can allow another choice, never another execution permit.
            if key in local:
                rc = ResultClass.RETRYABLE
            elif not isinstance(result, ToolResult):
                rc = ResultClass.FATAL
            resource = getattr(getattr(result, "exception", None), "_resource_failure_key", None)
            signature = resource or batch_fingerprint([call], proposal=self.proposal)
            replies[key].setdefault("_loop_guard", {})["failure"] = signature
            self.tracker.record_failure(call["name"], signature)
            self.tracker.record_attempt(signature)
            if evaluate(self.tracker, rc, config, remaining) == StopDecision.WRAP_UP:
                failures.append(rc)
                if resource and self.tracker.attempts[signature] > config.max_same_error_retries:
                    replies[key]["_loop_guard"]["stopped"] = "resource_access_blocked"
        # The final sample can still contain a valid correction or independent
        # work. Only an already exhausted, all-invalid proposal ends the turn.
        if any(reply.get("_loop_guard", {}).get("input_changed") for reply in replies.values()):
            self.rejections.clear()
        elif len(invalid) == len(rows) and charged and charged <= exhausted:
            failures.append(ResultClass.FATAL)
        if runtime.resource_stop_reason:
            for call, result, _, _ in rows:
                if isinstance(result, ToolResult) and getattr(result.exception, "_resource_failure_key", None):
                    replies[call["id"]].setdefault("_loop_guard", {})["stopped"] = "resource_access_blocked"
        if not failures and not rejected and all(not row[2] for row in rows):
            self.tracker.record_success()
        return failures, local
