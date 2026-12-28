"""Definition-only catalog and fresh compatibility projections."""
import asyncio

from .context import ToolContext
from .definitions import build_specs
from .registry import ToolRegistry


def build_tool_catalog() -> ToolRegistry:
    """Fresh registry over immutable definitions, with no request or handler state."""
    specs = build_specs()
    from core.config import get_settings
    if getattr(get_settings(), "mcp_connectors_enabled", False) is True:
        from .mcp_allowlist import registered_specs
        specs += registered_specs()
    return ToolRegistry(specs)


async def request_catalog(db, context: ToolContext, *, frozen: ToolRegistry | None = None) -> ToolRegistry:
    """Build a private catalog. An earlier sample may only lose managed tools."""
    registry = build_tool_catalog()
    if (db is None or not context.org_id
            or context.feature_flags.get("mcp_connectors_enabled") is not True
            or context.authorization_snapshot.get("access_denied_reason")):
        return registry

    from .mcp_grants import managed_tools, personal_read_scope
    if not personal_read_scope(context):
        return registry
    from .mcp_boundary import MCPError
    try:
        entries = await asyncio.to_thread(
            managed_tools, db, org_id=context.org_id, user_id=context.actor_user_id,
        )
    except Exception:
        # A failed credential lookup must not remove unrelated local tools.
        return registry
    if not entries:
        return registry
    from .mcp_spec import managed_spec
    for binding, tool in entries:
        if not personal_read_scope(context, binding):
            continue
        if frozen is not None and getattr(frozen.get(binding.name), "managed_read", None) != binding:
            continue
        try:
            registry.register(managed_spec(binding, tool))
        except (KeyError, TypeError, ValueError, MCPError):
            # An unsupported schema or conflicting alias never replaces a local tool.
            continue
    return registry


def build_capability_catalog(*, registry: ToolRegistry | None = None) -> ToolRegistry:
    """Stable capability mapping, including reviewed MCP specs while gated off."""
    from .mcp_allowlist import registered_specs
    managed = () if registry is None else tuple(
        spec for spec in registry.specs() if getattr(spec, "managed_read", None) is not None
    )
    return ToolRegistry((*build_specs(), *registered_specs(), *managed))


def definition_registry() -> ToolRegistry:
    """Definition projection source for old config factories and constants."""
    return ToolRegistry(build_specs())


def group_schemas(group: str) -> list[dict]:
    return [s.to_schema() for s in definition_registry().specs() if group in s.catalog_groups]


def validation_schemas(group: str) -> dict[str, dict]:
    return {s.name: s.to_legacy_validation_schema() for s in definition_registry().specs()
            if group in s.catalog_groups and s.legacy_validation_schema is not None}
