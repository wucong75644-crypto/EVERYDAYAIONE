"""Pure call decisions and ordered batches. No IO, execution or confirmation UI.

Adapters must normalize/resolve dangerous targets BEFORE deciding, retain the
binding server-side, and pass only authenticated confirmation outcomes. A binding
is a comparison value, not a signed credential. Recheck current scope/permissions
after confirmation and before cache/replay/dispatch. Runtime owns cancellation,
confirmation lifetime/consumption and execution; this module owns none of them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from typing import Any, Callable, Iterable, Mapping

from .action_rules import action_facts, direct_task_management, resolve_action
from .context import ToolContext
from .registry import ToolAccessDecision, ToolRegistry
from .spec import ToolSpec, freeze, thaw


def _digest(value: Any) -> str:
    def check(item: Any) -> None:
        if isinstance(item, Mapping):
            if any(not isinstance(key, str) for key in item):
                raise ValueError("JSON object keys must be strings")
            for child in item.values():
                check(child)
        elif isinstance(item, (tuple, list)):
            for child in item:
                check(child)

    check(value)
    raw = json.dumps(thaw(freeze(value)), sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConfirmationBinding:
    tool_name: str
    call_id: str
    arguments_digest: str
    scope_digest: str
    spec_digest: str


@dataclass(frozen=True)
class ToolConfirmation:
    """Trusted adapter output, never deserialized from model/client tool args."""

    binding: ConfirmationBinding
    status: str

    def __post_init__(self) -> None:
        if not isinstance(self.binding, ConfirmationBinding) or self.status not in {
            "approved", "rejected", "expired", "unconfirmed",
        }:
            raise ValueError("Invalid trusted confirmation")


@dataclass(frozen=True)
class ToolDecision:
    outcome: str
    reason: str
    risk_level: str
    operation: str
    parallelizable: bool
    cacheable: bool
    effects: tuple[str, ...]
    replay_requirement: str
    confirmation_binding: ConfirmationBinding | None = None


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in (self.call_id, self.name)):
            raise ValueError("ToolCall requires call_id and name")
        if not isinstance(self.arguments, Mapping):
            raise ValueError("ToolCall requires normalized object arguments")
        _digest(self.arguments)
        object.__setattr__(self, "arguments", freeze(self.arguments))


@dataclass(frozen=True)
class PlannedToolCall:
    call: ToolCall
    decision: ToolDecision


class ToolPolicy:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    @staticmethod
    def allows_request_action(limit, operation, *, spec=None, derived_effects=()):
        if limit is None:
            return True
        if operation != "read" or derived_effects:
            return False
        if limit == "partial_read":
            return spec is not None and spec.policy_rules.action_rule == "prebound_read"
        return limit == "read"

    @staticmethod
    def request_denial(spec, operation, *, derived_effects=()):
        return ToolDecision("deny", "request_action_restricted", spec.risk_level if spec else "safe",
                            operation, False, False, derived_effects or (spec.effects if spec else ()),
                            spec.replay_requirement if spec else "unspecified")

    @staticmethod
    def requires_read_action_check(spec: ToolSpec, context: ToolContext) -> bool:
        rules = spec.policy_rules
        if context.action_limit == "partial_read":
            return rules.action_rule == "prebound_read"
        return context.action_limit == "read" and bool(rules.action_rule or rules.optional_effects)

    @staticmethod
    def _mode_reason(spec: ToolSpec, context: ToolContext, operation: str, risk: str, *, catalog=False) -> str | None:
        rules = spec.policy_rules
        # A mixed capability can expose reads. Resolve its actual operation
        # from arguments at admission, never infer it from its catalog default.
        mixed_read = catalog and ToolPolicy.requires_read_action_check(spec, context)
        if not mixed_read and not ToolPolicy.allows_request_action(context.action_limit, operation, spec=spec):
            return "request_action_restricted"
        if operation == "unknown":
            return "unreviewed_operation"
        if context.permission_mode == "plan" and (
            not rules.plan_allowed or operation in {"business_write", "generation"} or risk == "dangerous"
        ):
            return "plan_forbidden"
        if context.execution_mode not in rules.execution_modes:
            return "execution_mode_forbidden"
        if context.execution_mode == "preflight" and (
            operation not in {"read", "analysis"} or risk == "dangerous"
        ):
            return "preflight_forbidden"
        # Existing scheduled snapshots contain names, not dangerous target grants.
        # Supporting unattended dangerous writes requires a separately reviewed contract.
        if context.execution_mode == "scheduled" and risk == "dangerous" and not (
            spec.name == "agent_reach" and context.entrypoint == "social_ops_scheduled"
            and context.scheduled_publish_grant is not None
        ):
            return "scheduled_dangerous_forbidden"
        return None

    def _action_reason(self, spec, context, facts):
        if facts.denied_reason:
            return facts.denied_reason
        # Name eligibility already checked the declared mode, except for mixed reads.
        if (facts.operation != spec.policy_rules.operation or facts.risk_level != spec.risk_level
                or self.requires_read_action_check(spec, context)):
            return self._mode_reason(spec, context, facts.operation, facts.risk_level)
        return None

    @staticmethod
    def _confirmation_scope(context):
        # The call ID is assigned later, but the owner scope must already exist.
        return context.conversation_id is not None or context.task_id is not None

    def offered_actions(self, spec, context):
        """After name eligibility, project only facts known before a call exists."""
        if spec.policy_rules.action_rule not in ('agent_reach', 'scheduled_task'):
            return None
        # The dedicated worker consumes an exact approved payload, never a model choice.
        if context.entrypoint == 'social_ops_scheduled':
            return {}
        actions = {}
        for action in spec.schema['function']['parameters']['properties']['action']['enum']:
            facts = action_facts(spec, action, context)
            if self._action_reason(spec, context, facts):
                continue
            if facts.risk_level == 'dangerous' and not (
                    context.confirmation_available and self._confirmation_scope(context)):
                continue
            actions[action] = facts.operation
        return actions

    def resolve_access(self, spec: ToolSpec, context: ToolContext) -> ToolAccessDecision:
        reason = self._mode_reason(spec, context, spec.policy_rules.operation, spec.risk_level, catalog=True)
        if reason is not None:
            return ToolAccessDecision(False, reason)
        snapshot = context.authorization_snapshot
        if snapshot.get("access_denied_reason"):
            return ToolAccessDecision(False, str(snapshot["access_denied_reason"]))
        if snapshot and snapshot.get("version", 1) != 1:
            return ToolAccessDecision(False, "execution_authorization_version_invalid")
        noninteractive = context.execution_mode != "interactive"
        if noninteractive or "allowed_tools" in snapshot:
            names = snapshot.get("allowed_tools")
            if (not isinstance(names, (list, tuple))
                    or any(not isinstance(name, str) or not name for name in names)):
                return ToolAccessDecision(False, "execution_authorization_required")
            if spec.name not in names:
                return ToolAccessDecision(False, "outside_execution_authorization")
        if noninteractive and (context.task_id is None or context.authorized_tool_names is None):
            return ToolAccessDecision(False, "execution_authorization_required")
        permissions = snapshot.get("permissions", {})
        for code in spec.policy_rules.required_permissions:
            if not isinstance(permissions, Mapping) or permissions.get(code) is not True:
                return ToolAccessDecision(False, f"business_permission_required:{code}")
        return ToolAccessDecision(True, "eligible")

    @staticmethod
    def _binding(spec: ToolSpec, context: ToolContext, arguments_digest: str) -> ConfirmationBinding | None:
        if context.call_id is None or not ToolPolicy._confirmation_scope(context):
            return None
        scope = {
            name: getattr(context, name) for name in (
                "actor_user_id", "workspace_owner_id", "org_id", "context_scope",
                "personal_context_allowed", "agent_domain", "permission_mode", "execution_mode",
                "entrypoint", "conversation_id", "task_id", "authorization_snapshot",
                "feature_flags", "resource_manifest", "resource_versions", "resource_access",
            )
        }
        scope["authorized_tool_names"] = (
            None if context.authorized_tool_names is None else sorted(context.authorized_tool_names)
        )
        rules = spec.policy_rules
        definition = {
            "schema": spec.schema, "handler": spec.handler_key, "executor": spec.executor_type,
            "risk": spec.risk_level, "effects": spec.effects, "replay": spec.replay_requirement,
            "operation": rules.operation, "plan": rules.plan_allowed, "modes": rules.execution_modes,
            "action_rule": rules.action_rule, "permissions": rules.required_permissions,
        }
        if getattr(spec, "managed_write", None) is not None:
            definition["managed_write"] = asdict(spec.managed_write)
        if rules.optional_effects:
            definition["optional_effects"] = rules.optional_effects
        return ConfirmationBinding(spec.name, context.call_id, arguments_digest, _digest(scope), _digest(definition))

    @staticmethod
    def _parallelizable(spec: ToolSpec, operation: str, risk: str) -> bool:
        return bool(
            spec.parallelizable
            and (operation in {"read", "analysis"}
                 or (spec.name == "generate_image" and operation == "generation"))
            and risk != "dangerous"
        )

    def uses_child_task(self, call: ToolCall, context_for: Callable[[str], ToolContext]) -> bool:
        """Single-call task isolation only. Never grants access or groups calls."""
        spec = self.registry.get(call.name)
        if not spec or not spec.parallelizable:
            return False
        if spec.policy_rules.action_rule is None:
            return self._parallelizable(spec, spec.policy_rules.operation, spec.risk_level)
        facts = resolve_action(spec, call.arguments, context=context_for(call.call_id))
        return not facts.denied_reason and self._parallelizable(spec, facts.operation, facts.risk_level)

    def decide(
        self, name: str, context: ToolContext, arguments: Mapping[str, Any], *,
        confirmation: ToolConfirmation | None = None,
    ) -> ToolDecision:
        """Resolve the canonical Spec; arbitrary supplied Specs cannot grant access.

        Names in allowed/advertised, task_id, auto, JSON approval fields and cache
        eligibility are never approvals. Exceptions propagate without a fallback.
        """
        spec = self.registry.get(name)
        access = self.registry.check_access(name, context, policy=self)
        operation = spec.policy_rules.operation if spec else "unknown"
        risk = spec.risk_level if spec else "unknown"

        effects = spec.effects if spec else ("unknown",)
        replay = spec.replay_requirement if spec else "unspecified"

        def result(outcome: str, reason: str, binding: ConfirmationBinding | None = None) -> ToolDecision:
            parallel = bool(spec and outcome == "allow" and self._parallelizable(spec, operation, risk))
            return ToolDecision(
                outcome, reason, risk, operation, parallel,
                bool(spec and spec.cacheable_for(operation) and not spec.policy_rules.optional_effects and not (
                    spec.policy_rules.action_rule == "scheduled_task" and direct_task_management(context)
                )), effects,
                replay, binding,
            )

        if name == "activate_skill" and context.execution_mode in {"scheduled", "preflight"}:
            return result("deny", "SKILL_SCHEDULED_ACTIVATION_FORBIDDEN")
        if not access.allowed:
            if access.reason == "request_action_restricted":
                return self.request_denial(spec, operation)
            return result("deny", access.reason)
        try:
            if not isinstance(arguments, Mapping):
                raise ValueError("Normalized arguments must be an object")
            arguments_digest = _digest(arguments)
        except (TypeError, ValueError):
            return result("deny", "invalid_normalized_arguments")
        facts = resolve_action(spec, arguments, context=context)
        operation, risk = facts.operation, facts.risk_level
        if facts.record_required:
            replay = "record_required"
        if facts.derived_effects:
            effects = tuple(e for e in effects if e != "none") + facts.derived_effects
            if context.execution_mode == "preflight":
                return result("deny", "preflight_forbidden")
            if not self.allows_request_action(context.action_limit, operation, spec=spec, derived_effects=effects):
                return result("deny", "request_action_restricted")
        if reason := self._action_reason(spec, context, facts):
            return result("deny", reason)
        # A dangerous action-bearing Spec needs reviewed action facts or an enum.
        props = spec.schema["function"]["parameters"]["properties"] if spec.schema else {}
        if spec.policy_rules.action_rule is None and "action" in props:
            choices = props["action"].get("enum")
            if choices is not None and arguments.get("action") not in choices:
                return result("deny", "unknown_action")
            if choices is None and risk == "dangerous":
                return result("deny", "unreviewed_dangerous_action")
        from .resource_access import FILE_ACTIONS, ResourceAccessBoundary
        if name in FILE_ACTIONS and context.resource_access:
            boundary = ResourceAccessBoundary.from_dict(context.resource_access)
            if boundary.unavailable_reason:
                return result("deny", boundary.unavailable_reason)
            if not boundary.permits(FILE_ACTIONS[name]):
                return result("deny", "RESOURCE_ACTION_DENIED")
        if context.entrypoint == "social_ops_scheduled":
            from services.social_ops.publish_worker import ScheduledPublishGrant
            grant = context.scheduled_publish_grant
            if (isinstance(grant, ScheduledPublishGrant) and grant.valid_scope(context)
                    and grant.permits(name, arguments)):
                return result("allow", "exact_scheduled_publish_authorization")
            return result("deny", "scheduled_dangerous_forbidden")
        if risk != "dangerous":
            return result("allow", "resource_notice" if risk == "confirm" else "allowed")
        binding = self._binding(spec, context, arguments_digest)
        if binding is None:
            return result("deny", "confirmation_scope_required")
        if not context.confirmation_available:
            return result("deny", "confirmation_unavailable", binding)
        if confirmation is None:
            return result("require_confirmation", "dangerous_confirmation_required", binding)
        if not isinstance(confirmation, ToolConfirmation):
            return result("deny", "invalid_confirmation", binding)
        if confirmation.binding != binding:
            return result("deny", "confirmation_binding_mismatch", binding)
        if confirmation.status == "expired":
            return result("deny", "confirmation_expired", binding)
        if confirmation.status == "rejected":
            return result("deny", "confirmation_rejected", binding)
        if confirmation.status != "approved":
            return result("deny", "confirmation_unconfirmed", binding)
        return result("allow", "confirmed", binding)

    def plan_batches(
        self, calls: Iterable[ToolCall], context: ToolContext, *,
        confirmations: Mapping[str, ToolConfirmation] | None = None,
    ) -> tuple[tuple[PlannedToolCall, ...], ...]:
        """Contiguous parallel calls only. Denied/pending calls remain barriers.

        The consumer must inspect every decision; batches are not permission to
        execute. No waiting, locks, tasks, cache reads or handler invocations occur.
        """
        calls = tuple(calls)
        if len({call.call_id for call in calls}) != len(calls):
            raise ValueError("Duplicate tool call_id")
        batches: list[tuple[PlannedToolCall, ...]] = []
        pending: list[PlannedToolCall] = []
        for call in calls:
            decision = self.decide(
                call.name, replace(context, call_id=call.call_id), call.arguments,
                confirmation=(confirmations or {}).get(call.call_id),
            )
            planned = PlannedToolCall(call, decision)
            if decision.parallelizable:
                pending.append(planned)
            else:
                if pending:
                    batches.append(tuple(pending))
                    pending = []
                batches.append((planned,))
        if pending:
            batches.append(tuple(pending))
        return tuple(batches)
