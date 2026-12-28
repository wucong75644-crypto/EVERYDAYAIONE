"""Request-local intersection of operator, installation and personal MCP read grants."""

from dataclasses import dataclass
import json
import re
from uuid import UUID

from core.config import get_settings

from .mcp_boundary import MCPError
from . import mcp_profiles
from .mcp_org import scoped_mcp_database
from .mcp_profiles import ManagedProfile


@dataclass(frozen=True, slots=True)
class ManagedRead:
    org_id: str
    user_id: str
    instance_id: str
    profile_id: str
    profile_version: str
    credential_version: int
    digest: str
    name: str
    remote_name: str


def personal_read_scope(context, binding: ManagedRead | None = None) -> bool:
    """A personal grant never follows its principal into a shared workspace."""
    return (context.context_scope == "user" and context.personal_context_allowed is True
            and bool(context.org_id and context.actor_user_id)
            and context.actor_user_id == context.workspace_owner_id
            and (binding is None or (binding.user_id == context.actor_user_id
                                     and binding.org_id == context.org_id)))


_GRANT_FIELDS = {"org_id", "user_id", "instance_id", "profile_version", "credential_version", "digest"}


def _unique_object(pairs):
    row = dict(pairs)
    return row if len(row) == len(pairs) else None


def _identity(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value and bool(UUID(value).int)
    except ValueError:
        return False


def _version(value):
    return type(value) is int and 0 < value <= 2147483647


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _grants(org_id, user_id):
    settings = get_settings()
    if (settings.mcp_connectors_enabled is not True or settings.mcp_management_enabled is not True
            or not _identity(org_id) or not _identity(user_id)):
        return set()
    rows = json.loads(settings.mcp_read_grants_json, object_pairs_hook=_unique_object)
    if not isinstance(rows, list):
        return set()
    return {
        (row["instance_id"], row["profile_version"], row["credential_version"], row["digest"])
        for row in rows
        if isinstance(row, dict) and row.keys() == _GRANT_FIELDS
        and row["org_id"] == org_id and row["user_id"] == user_id
        and _identity(row["instance_id"]) and _version(row["credential_version"])
        and _digest(row["profile_version"]) and _digest(row["digest"])
    }


def _candidates(db, org_id, user_id):
    grants = _grants(org_id, user_id)
    if not grants:
        return
    profiles = mcp_profiles.managed_profiles()
    if not profiles:
        return
    scoped = scoped_mcp_database(db, org_id=org_id, actor_user_id=user_id)
    rows = scoped.rpc("api_mcp_installations", {"p_org_id": org_id}).execute().data["instances"]
    for row in rows:
        try:
            profile = profiles.get(row["profile_id"])
            if (not profile or row["profile_version"] != profile.profile_version
                    or row["enabled"] is not True or row["removed"] is not False
                    or row["credential_mine"] is not True or row["credential_configured"] is not True
                    or row["health"] != "connected" or not _version(row["revision"])
                    or not _version(row["credential_version"]) or not _identity(row["instance_id"])
                    or not _digest(row["snapshot_digest"]) or not isinstance(row["approved"], list)
                    or not isinstance(row["tools"], list)):
                continue
            for tool in row["tools"]:
                if not isinstance(tool, dict) or not _digest(tool.get("digest")):
                    continue
                digest = tool["digest"]
                if (digest not in row["approved"] or
                        (row["instance_id"], profile.profile_version, row["credential_version"], digest)
                        not in grants):
                    continue
                if not all(isinstance(tool.get(k), str) and tool[k] for k in ("name", "remote_name")):
                    continue
                binding = ManagedRead(org_id, user_id, row["instance_id"], profile.profile_id,
                                      profile.profile_version, row["credential_version"], digest,
                                      tool["name"], tool["remote_name"])
                yield scoped, row, profile, binding, tool
        except (KeyError, TypeError, ValueError):
            continue


def _recheck(scoped, row, binding, include_material):
    data = scoped.rpc("api_mcp_read_material", {
        "p_org_id": binding.org_id, "p_instance_id": binding.instance_id,
        "p_revision": row["revision"], "p_profile_version": binding.profile_version,
        "p_credential_version": binding.credential_version, "p_snapshot_digest": row["snapshot_digest"],
        "p_tool_digest": binding.digest, "p_tool_name": binding.name,
        "p_remote_name": binding.remote_name, "p_include_material": include_material,
    }).execute().data
    expected = {"credential_version", "envelope"} if include_material else {"credential_version"}
    if (not isinstance(data, dict) or data.keys() != expected or not _version(data["credential_version"])
            or data["credential_version"] != binding.credential_version
            or (include_material and not isinstance(data["envelope"], dict))):
        raise MCPError("MCP_AUTH_FAILED")
    return data


def managed_tools(db, *, org_id: str, user_id: str) -> tuple[tuple[ManagedRead, dict], ...]:
    """List only personal, explicitly granted tools. Discovery never retrieves an envelope."""
    result = []
    try:
        for scoped, row, _, binding, tool in _candidates(db, org_id, user_id):
            try:
                _recheck(scoped, row, binding, False)
            except Exception:
                continue
            result.append((binding, tool))
    except Exception:
        return ()
    return tuple(result)


def read_access(db, binding: ManagedRead, *, include_material: bool = False) -> tuple[ManagedProfile, dict]:
    """Re-resolve the live snapshot at each boundary without expanding a frozen binding."""
    if (type(binding) is not ManagedRead or type(include_material) is not bool
            or not _version(binding.credential_version)):
        raise MCPError("MCP_AUTH_FAILED")
    try:
        for scoped, row, profile, current, _ in _candidates(db, binding.org_id, binding.user_id):
            if current == binding:
                return profile, _recheck(scoped, row, current, include_material)
    except Exception:
        pass
    raise MCPError("MCP_AUTH_FAILED")
