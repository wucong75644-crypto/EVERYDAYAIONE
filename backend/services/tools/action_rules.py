"""Pure action lookup; ApiEntry.is_write remains the ERP risk authority."""

from dataclasses import dataclass
from typing import Any, Mapping

from .spec import ToolSpec, thaw


@dataclass(frozen=True)
class ActionFacts:
    operation: str
    risk_level: str
    denied_reason: str | None = None
    derived_effects: tuple[str, ...] = ()
    record_required: bool = False


def direct_task_management(context) -> bool:
    """Trusted interactive intent; model arguments cannot enable this path."""
    return bool(context is not None and context.entrypoint == "model"
                and context.execution_mode == "interactive"
                and context.permission_mode != "plan"
                and context.feature_flags.get("scheduled_task_direct_enabled") is True)


def action_facts(spec, action, context, *, platform=None):
    """Classify an action name. Only real calls can bind a publish target."""
    rule = spec.policy_rules.action_rule
    if rule == 'agent_reach':
        from services.agent.agent_reach.contracts import READ_ACTIONS, WRITE_ACTIONS
        if action in READ_ACTIONS:
            return ActionFacts('read', 'safe')
        if action in WRITE_ACTIONS:
            if context is not None and context.execution_mode != 'interactive' and not (
                context.entrypoint == 'social_ops_scheduled' and platform == 'xiaohongshu'
                and action == 'create_post' and context.scheduled_publish_grant is not None):
                return ActionFacts('business_write', 'dangerous', 'agent_reach_background_write_forbidden')
            if action == 'set_like':
                return ActionFacts('business_write', 'safe', record_required=True)
            return ActionFacts('business_write', 'dangerous')
    elif rule == 'scheduled_task':
        if action == 'list':
            return ActionFacts('read', spec.risk_level)
        if action in ('create', 'update', 'pause', 'resume', 'delete'):
            return ActionFacts('business_write' if direct_task_management(context) else 'proposal', spec.risk_level)
    return ActionFacts(spec.policy_rules.operation, spec.risk_level, 'unknown_action')


def resolve_action(spec: ToolSpec, arguments: Mapping[str, Any], *, context=None) -> ActionFacts:
    rule = spec.policy_rules.action_rule
    operation, risk = spec.policy_rules.operation, spec.risk_level
    if rule == 'prebound_read':
        return ActionFacts(operation, risk, 'request_action_restricted' if arguments else None)
    if spec.policy_rules.optional_effects:
        # A malformed switch must never be interpreted as opt-out.
        effects = tuple(effect for key, effect, _ in spec.policy_rules.optional_effects
                        if arguments.get(key, False) is not False)
        return ActionFacts(operation, risk, derived_effects=effects)
    if rule is None:
        return ActionFacts(operation, risk)
    if rule == 'agent_reach':
        from services.agent.agent_reach.contracts import ReachRequest, ReachError
        try:
            # ToolCall freezes nested JSON arrays/maps; restore their JSON types
            # before strict domain validation, as the dispatcher does for handlers.
            from services.agent.agent_reach.web_links import resolve_link_args
            request = ReachRequest.model_validate(resolve_link_args(
                thaw(arguments), getattr(context, 'web_link_refs', None)))
        except ReachError as error:
            reason = {
                'INVALID_URL_REFERENCE': 'invalid_web_link_reference',
                'INVALID_URL': 'invalid_agent_reach_url',
            }.get(error.code, 'invalid_agent_reach_arguments')
            return ActionFacts(operation, risk, reason)
        except Exception:
            return ActionFacts(operation, risk, 'invalid_agent_reach_arguments')
        return action_facts(spec, request.action, context, platform=request.platform)
    action = arguments.get("action")
    if not isinstance(action, str) or not action:
        return ActionFacts(operation, risk, "unknown_action")
    if rule == "scheduled_task":
        return action_facts(spec, action, context)

    from services.kuaimai.registry import (
        AFTERSALES_REGISTRY, BASIC_REGISTRY, DISTRIBUTION_REGISTRY, PRODUCT_REGISTRY,
        PURCHASE_REGISTRY, TOOL_REGISTRIES, TRADE_REGISTRY, WAREHOUSE_REGISTRY,
    )

    if rule == "erp_write":
        # The category selects the same source registry as the legacy handler.
        categories = {
            "basic": BASIC_REGISTRY, "product": PRODUCT_REGISTRY,
            "trade": TRADE_REGISTRY, "aftersales": AFTERSALES_REGISTRY,
            "warehouse": WAREHOUSE_REGISTRY, "purchase": PURCHASE_REGISTRY,
            "distribution": DISTRIBUTION_REGISTRY,
        }
        category = arguments.get("category")
        registry = categories.get(category) if isinstance(category, str) else None
        if registry is None:
            return ActionFacts(operation, risk, "unknown_erp_category")
    else:
        target = arguments.get("tool") if rule == "erp_raw_read" else spec.handler_key
        registry = TOOL_REGISTRIES.get(target) if isinstance(target, str) else None
    entry = registry.get(action) if registry is not None else None
    if entry is None:
        return ActionFacts(operation, risk, "unknown_erp_action")
    if entry.is_write:
        if rule != "erp_write":
            return ActionFacts("business_write", "dangerous", "erp_query_write_forbidden")
        return ActionFacts("business_write", "dangerous")
    if rule == "erp_write":
        return ActionFacts("read", risk, "erp_execute_requires_write_action")
    return ActionFacts(operation, risk)
