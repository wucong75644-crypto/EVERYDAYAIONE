"""The ordinary persistent kernel sees the entire workspace, including previous variables."""

from services.tools.resource_access import ResourceAccessBoundary, resource_boundary


def full_workspace(context):
    """Reuse the live read boundary. An exact file or a malformed list never grants a mount."""
    try:
        access = context.resource_access
        if any(not isinstance(rule[key], (tuple, list))
               for rule in access["rules"] for key in ("directories", "actions", "paths")):
            return False
        flags = getattr(context, "feature_flags", {})
        from services.tools.registry import within_authorized_scope
        return (within_authorized_scope("code_execute", getattr(context, "authorized_tool_names", None))
                and not getattr(context, "authorization_snapshot", {}).get("access_denied_reason")
                and flags.get("file_workspace_enabled", True) is True
                and flags.get("sandbox_enabled", True) is True
                and ResourceAccessBoundary.from_dict(access).can_read_workspace)
    except (KeyError, AttributeError, TypeError, ValueError):
        return False


def check_current(owner, bound):
    """The executor copy can only narrow the live host scope, never replace it."""
    from core.config import get_settings
    settings = get_settings()
    if not settings.file_workspace_enabled or not settings.sandbox_enabled or not full_workspace(bound):
        raise PermissionError("TASK_SANDBOX_RESULT_SCOPE_DENIED")
    current = resource_boundary(owner)
    if not current.can_read_workspace or current.as_dict() != dict(bound.resource_access):
        raise PermissionError("TASK_SANDBOX_RESULT_SCOPE_DENIED")
