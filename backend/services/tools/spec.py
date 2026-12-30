"""Immutable facts shared by catalog, policy and compatibility projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from types import MappingProxyType
from typing import Any, Mapping


def freeze(value: Any) -> Any:
    """Take an immutable snapshot of JSON-shaped metadata."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"Not snapshot metadata: {type(value).__name__}")


def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


class Exposure(str, Enum):
    PUBLIC = "public"
    LEGACY_INTERNAL = "legacy_internal"


@dataclass(frozen=True, kw_only=True)
class ToolPolicyRules:
    """Reviewed policy facts; independent of risk, effects and cache eligibility.

    Old/custom specs without reviewed rules fail closed until explicitly declared.
    action_rule selects a pure domain resolver, never a business handler.
    """

    operation: str = "unknown"
    plan_allowed: bool = False
    execution_modes: tuple[str, ...] = ("interactive",)
    action_rule: str | None = None
    required_permissions: tuple[str, ...] = ()
    # Reviewed opt-in boolean parameters, their effects and optional model guidance.
    optional_effects: tuple[tuple[str, str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.operation not in {"unknown", "read", "analysis", "business_write", "generation", "proposal"}:
            raise ValueError("Invalid policy operation")
        if type(self.plan_allowed) is not bool:
            raise ValueError("plan_allowed must be explicit")
        if isinstance(self.execution_modes, str) or not self.execution_modes or any(
            mode not in {"interactive", "scheduled", "preflight"} for mode in self.execution_modes
        ):
            raise ValueError("Invalid policy execution_modes")
        if self.action_rule not in {None, "erp_query", "erp_write", "erp_raw_read", "scheduled_task", "agent_reach", "prebound_read"}:
            raise ValueError("Invalid policy action_rule")
        if self.optional_effects:
            if self.action_rule or self.operation != "read":
                raise ValueError("Optional effects require a static read operation")
            for key, effect, guidance in self.optional_effects:
                if not (isinstance(key, str) and key and isinstance(effect, str) and effect
                        and isinstance(guidance, str)):
                    raise ValueError("Invalid optional effect")
            object.__setattr__(self, "optional_effects", tuple(map(tuple, self.optional_effects)))
        if isinstance(self.required_permissions, str) or any(
            not isinstance(code, str) or not code.strip() for code in self.required_permissions
        ):
            raise ValueError("Invalid required_permissions")
        object.__setattr__(self, "execution_modes", tuple(self.execution_modes))
        object.__setattr__(self, "required_permissions", tuple(self.required_permissions))


@dataclass(frozen=True, kw_only=True)
class ToolAvailability:
    requires_org: bool = False
    requires_personal_context: bool = False
    feature_flags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("requires_org", "requires_personal_context"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"Invalid availability.{name}")
        if any(not isinstance(flag, str) or not flag.strip() for flag in self.feature_flags):
            raise ValueError("Invalid availability.feature_flags")
        object.__setattr__(self, "feature_flags", tuple(self.feature_flags))


@dataclass(frozen=True, kw_only=True)
class DiscoveryEntry:
    """Reviewed search terms for one action. Exclusions never count as positive evidence."""

    actions: tuple[str, ...] = ()
    objects: tuple[str, ...] = ()
    purposes: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    # Exact schema action or optional side-effect parameter, independent of search terms.
    action: str | None = None

    def __post_init__(self) -> None:
        if self.action is not None and (not isinstance(self.action, str) or not self.action.strip()
                                        or self.action != self.action.strip()):
            raise ValueError("Invalid discovery action")
        for name in ("actions", "objects", "purposes", "aliases", "exclusions"):
            terms = getattr(self, name)
            if not isinstance(terms, (tuple, list)) or any(
                not isinstance(term, str) or not term.strip() for term in terms
            ):
                raise ValueError(f"Invalid discovery {name}")
            object.__setattr__(self, name, tuple(dict.fromkeys(term.strip().casefold() for term in terms)))
        if not (self.actions or self.objects or self.purposes or self.aliases):
            raise ValueError("Discovery requires positive terms")


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    name: str
    schema: Mapping[str, Any] | None
    domain: str
    availability: ToolAvailability
    risk_level: str
    parallelizable: bool
    cacheable: bool
    effects: tuple[str, ...]
    executor_type: str
    handler_key: str
    exposure: Exposure
    source: str
    capability: str | None = None
    definition_kind: str = "legacy"
    compatibility_notes: tuple[str, ...] = ()
    legacy_validation_schema: Mapping[str, Any] | None = None
    policy_rules: ToolPolicyRules = field(default_factory=ToolPolicyRules)
    replay_requirement: str = "unspecified"
    catalog_order: int = 0
    catalog_groups: tuple[str, ...] = ()
    core: bool = False
    legacy_plan_visible: bool = True
    schema_variants: Mapping[str, Any] = field(default_factory=dict)

    # Potential outputs for discovery and attempt tracking, never proof of publication.
    delivery_kinds: tuple[str, ...] = ()
    discovery: tuple[DiscoveryEntry, ...] = ()

    # Domain hints apply only after the host verifies visibility and live authority.
    catalog_revision = 1  # Bump on behavior-only changes to a specialized catalog projection.
    requires_saved_revision = False
    lookup_field = None
    lookup_guidance = None

    def supports_lookup(self, read_parameters: Mapping[str, Any]) -> bool:
        return bool(self.lookup_field and self.lookup_field in read_parameters)

    def describe_usage(self, context, actions, parameters=None) -> str | None:
        return None

    def cacheable_for(self, operation: str) -> bool:
        """A domain may narrow static eligibility after live action classification."""
        return self.cacheable

    def operation_target(self, arguments: Mapping[str, Any]) -> tuple[dict, str | None] | None:
        """Return comparison inputs and an optional target, or None for no comparison protocol."""
        return None

    def targets_overlap(self, first: str | None, second: str | None) -> bool:
        """Without a domain comparator, target independence is unknown."""
        return True

    def pending_targets_overlap(self, first: str | None, second: str | None) -> bool:
        """A pending operation may still affect a different selector's destination."""
        return self.targets_overlap(first, second)

    @property
    def static_safe_read(self) -> bool:
        return (self.executor_type == "legacy" and self.policy_rules.action_rule is None
                and not self.policy_rules.optional_effects
                and self.policy_rules.operation == "read" and self.risk_level == "safe"
                and self.replay_requirement != "record_required")

    def __post_init__(self) -> None:
        if type(self.catalog_order) is not int or self.catalog_order < 0:
            raise ValueError("Invalid catalog_order")
        if type(self.core) is not bool or type(self.legacy_plan_visible) is not bool:
            raise ValueError("Invalid catalog presentation flags")
        object.__setattr__(self, "catalog_groups", tuple(self.catalog_groups))
        if not isinstance(self.delivery_kinds, tuple) or any(not isinstance(kind, str) or not kind for kind in self.delivery_kinds):
            raise ValueError("Invalid delivery_kinds")
        for variant in self.schema_variants.values():
            if variant.get("function", {}).get("name") != self.name:
                raise ValueError("Schema variant must preserve tool name")
        object.__setattr__(self, "schema_variants", freeze(self.schema_variants))
        if not isinstance(self.policy_rules, ToolPolicyRules):
            raise ValueError("Invalid policy_rules")
        if self.policy_rules.action_rule == "prebound_read":
            # The adapter receives only a previously authorized fragment.
            # No selector, alternate source or wider input can come from a call.
            params = (self.schema or {}).get("function", {}).get("parameters", {})
            if (self.policy_rules.operation != "read" or self.effects != ("none",) or self.cacheable
                    or params.get("properties") != {} or params.get("additionalProperties") is not False):
                raise ValueError("Prebound reads require a closed parameterless, uncached reader")
        if self.policy_rules.optional_effects:
            params = (self.schema or {}).get("function", {}).get("parameters", {})
            for key, _, _ in self.policy_rules.optional_effects:
                field_schema = params.get("properties", {}).get(key, {})
                if (field_schema.get("type") != "boolean" or key in params.get("required", ())
                        or field_schema.get("default", False) is not False):
                    raise ValueError("Expected an optional, default-off boolean effect")
        if self.replay_requirement not in {"unspecified", "reexecute_allowed", "record_required"}:
            raise ValueError("Invalid replay_requirement")
        for field in ("name", "handler_key", "source"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"ToolSpec missing/invalid {field}")
        if self.domain not in {"general", "erp", "shared"}:
            raise ValueError(f"Invalid domain: {self.domain}")
        if not isinstance(self.availability, ToolAvailability):
            raise ValueError("ToolSpec missing availability")
        if self.risk_level not in {"safe", "confirm", "dangerous"}:
            raise ValueError("ToolSpec missing/invalid risk_level")
        if self.executor_type not in {"legacy", "mcp"}:
            raise ValueError("Invalid executor_type")
        if self.capability is not None and (not isinstance(self.capability, str) or
                re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", self.capability) is None):
            raise ValueError("Invalid capability")
        if self.executor_type == "mcp" and self.capability is None:
            raise ValueError("MCP ToolSpec requires capability")
        if not isinstance(self.exposure, Exposure):
            raise ValueError("ToolSpec missing exposure")
        if self.definition_kind not in {"explicit", "legacy"}:
            raise ValueError("Invalid definition_kind")
        if type(self.parallelizable) is not bool or type(self.cacheable) is not bool:
            raise ValueError("parallelizable and cacheable must be declared separately")
        if not self.effects or any(not isinstance(item, str) or not item.strip() for item in self.effects):
            raise ValueError("ToolSpec must declare effects (use 'unknown' if unreviewed)")
        object.__setattr__(self, "effects", tuple(self.effects))
        object.__setattr__(self, "compatibility_notes", tuple(self.compatibility_notes))
        if self.legacy_validation_schema is not None:
            if not isinstance(self.legacy_validation_schema, Mapping):
                raise ValueError("Invalid legacy_validation_schema")
            object.__setattr__(self, "legacy_validation_schema", freeze(self.legacy_validation_schema))
        if not isinstance(self.discovery, (tuple, list)) or any(
            not isinstance(entry, DiscoveryEntry) for entry in self.discovery
        ):
            raise ValueError("Invalid discovery entries")
        object.__setattr__(self, "discovery", tuple(self.discovery))
        if self.discovery and self.exposure is not Exposure.PUBLIC:
            raise ValueError("Discovery requires a public definition")
        if self.schema is None:
            if self.exposure is Exposure.PUBLIC:
                raise ValueError(f"Public tool {self.name} missing schema")
            return
        if not isinstance(self.schema, Mapping):
            raise ValueError(f"Invalid original schema: {self.name}")
        function = self.schema.get("function")
        if not isinstance(function, Mapping):
            raise ValueError(f"Invalid original schema function: {self.name}")
        parameters = function.get("parameters")
        if not isinstance(parameters, Mapping):
            raise ValueError(f"Invalid original schema parameters: {self.name}")
        if (self.schema.get("type") != "function" or function.get("name") != self.name
                or not isinstance(function.get("description"), str)
                or parameters.get("type") != "object"
                or not isinstance(parameters.get("properties"), Mapping)):
            raise ValueError(f"Invalid original schema: {self.name}")
        required = parameters.get("required", ())
        if not isinstance(required, (list, tuple)) or any(key not in parameters["properties"] for key in required):
            raise ValueError(f"Invalid schema required fields: {self.name}")
        if self.discovery:
            action = parameters["properties"].get("action", {})
            if not isinstance(action, Mapping):
                raise ValueError("Invalid discovery action schema")
            actions = action.get("enum", ())
            if "enum" in action and (not isinstance(actions, (list, tuple)) or not actions or
                    any(not isinstance(key, str) or not key.strip() for key in actions)):
                raise ValueError("Invalid discovery action enum")
            optional = {key for key, _, _ in self.policy_rules.optional_effects}
            for entry in self.discovery:
                if actions and entry.action not in actions:
                    raise ValueError("Discovery requires an existing schema action")
                if not actions and entry.action is not None and entry.action not in optional:
                    raise ValueError("Unknown discovery effect")
        object.__setattr__(self, "schema", freeze(self.schema))

    def to_schema(self, variant: str | None = None) -> dict[str, Any] | None:
        """Return a fresh original schema, never the catalog's mutable storage."""
        return thaw(self.schema_variants[variant] if variant is not None else self.schema)

    def to_legacy_validation_schema(self) -> dict[str, Any] | None:
        """Preserve old partial validators separately from model-facing schema."""
        return thaw(self.legacy_validation_schema)
