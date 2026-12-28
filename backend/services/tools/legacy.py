"""Compatibility catalog API and presentation adapter; no independent policy or definitions."""

from __future__ import annotations

from collections import Counter
from typing import Iterable, Mapping

from .context import ToolContext
from .registry import ToolRegistry
from .spec import Exposure, ToolAvailability, ToolSpec


def __getattr__(name: str):
    """Preserve old diagnostic imports without restoring metadata ownership."""
    if name == "legacy_policy_rules":
        from .legacy_policy import legacy_policy_rules
        return legacy_policy_rules
    if name not in {"_INTERNAL_SOURCES", "_COMPATIBILITY", "_EFFECTS"}:
        raise AttributeError(name)
    from .catalog import build_tool_catalog
    specs = build_tool_catalog().specs()
    if name == "_COMPATIBILITY":
        return {s.name: s.compatibility_notes for s in specs if s.compatibility_notes}
    if name == "_EFFECTS":
        # Original diagnostic subset, not a source used by execution.
        selected = {"code_execute", "file_analyze", "restore_file", "manage_scheduled_task",
                    "fetch_all_pages", "get_conversation_context"}
        return {s.name: s.effects for s in specs if s.name in selected}
    original_sources = {
        "fetch_all_pages": "config.erp_tools.build_fetch_all_pages_tool",
        "get_conversation_context": "services.agent.conversation_tool_mixin.ConversationToolMixin",
    }
    return {s.name: original_sources.get(s.name, s.source)
            for s in specs if s.exposure is Exposure.LEGACY_INTERNAL}


class LegacyAdvertisement:
    """Reuse current core/plan display rules, then intersect in the Registry.

    ERP consumers can supply their existing initial tool selection explicitly.
    Discovered names affect presentation only; even arbitrary names cannot grant
    access. Scheduled/preflight callers must supply their frozen display names.
    """

    def __init__(
        self, initial_names: Iterable[str] | None = None, *, registry: ToolRegistry | None = None,
    ) -> None:
        self.registry = registry
        self.initial_names = None if initial_names is None else frozenset(initial_names)

    def names(self, context: ToolContext, discovered_names: frozenset[str]) -> frozenset[str]:
        flags = context.feature_flags
        general_chat = context.execution_mode == "interactive" and context.agent_domain == "general"
        include_core = general_chat and self.initial_names is None
        include_authoring = (
            general_chat and context.permission_mode in {"ask", "auto"}
            and flags.get("skill_catalog_enabled") is True
            and flags.get("skill_chat_creation_enabled") is True
        )
        registry = self.registry
        if registry is None and (include_core or include_authoring):
            # Standalone compatibility callers may not own a Registry.
            registry = build_legacy_catalog()
        initial = self.initial_names or frozenset()
        if include_core:
            from config.chat_tools import get_core_specs
            initial = frozenset(
                spec.name for spec in get_core_specs(
                    context.org_id, mode=context.permission_mode, registry=registry,
                )
            )
        if include_authoring:
            # Chat Skill discovery and proposals are available in interactive
            # personal context only. Organization/platform targets still use
            # the separately authorized proposal flow; keep these tools out
            # of planners and scheduled work.
            initial |= frozenset(
                spec.name for spec in registry.specs()
                if "skill_authoring" in spec.catalog_groups
            )
        # Current scheduled/preflight loops do not dynamically expand tools.
        if context.execution_mode != "interactive":
            return initial
        # Offer reviewed actions directly. Registry/Policy still enforce the host ceiling.
        from .mcp_allowlist import TOOL_NAME
        mcp_names = {TOOL_NAME} if context.feature_flags.get("mcp_connectors_enabled") is True else set()
        if general_chat and registry is not None and flags.get("mcp_connectors_enabled") is True:
            from .mcp_spec import managed_binding
            mcp_names.update(spec.name for spec in registry.specs() if managed_binding(spec))
        knowledge_names = {'knowledge_outline','knowledge_search','knowledge_read','knowledge_follow_reference'} if context.feature_flags.get('knowledge_refs_present') else set()
        if flags.get('knowledge_auto_discovery'):knowledge_names.add('knowledge_discover')
        return initial | discovered_names | mcp_names | knowledge_names


def build_legacy_catalog() -> ToolRegistry:
    """Compatibility name for the complete Spec-owned catalog."""
    from .catalog import build_tool_catalog
    return build_tool_catalog()


def validate_legacy_coverage(
    registry: ToolRegistry, *, public_schemas: Iterable[Mapping], handler_names: Iterable[str],
) -> tuple[str, ...]:
    """Compare a full (organization) directory by name AND entire schema.

    Caller supplies actual legacy definitions/handler keys. This makes drift and
    missing bindings testable without creating a business executor at import time.
    """
    issues: list[str] = []
    schemas = list(public_schemas)
    names = [schema.get("function", {}).get("name") for schema in schemas]
    for name, count in Counter(names).items():
        if count > 1:
            issues.append(f"duplicate_schema:{name}")
    public_names = set(names)
    specs = {spec.name: spec for spec in registry.specs()}
    declared_public = {name for name, spec in specs.items() if spec.exposure is Exposure.PUBLIC}
    for name in sorted(public_names - declared_public, key=str):
        issues.append(f"missing_public_spec:{name}")
    for name in sorted(declared_public - public_names):
        issues.append(f"unexpected_public_spec:{name}")
    for schema, name in zip(schemas, names):
        if name in specs and specs[name].to_schema() != schema:
            issues.append(f"schema_mismatch:{name}")
    handlers = set(handler_names)
    for name, spec in specs.items():
        if spec.handler_key not in handlers:
            issues.append(f"missing_handler:{name}:{spec.handler_key}")
    bound_handlers = {spec.handler_key for spec in specs.values()}
    for name in sorted(handlers - bound_handlers):
        issues.append(f"missing_handler_spec:{name}")
    return tuple(issues)
