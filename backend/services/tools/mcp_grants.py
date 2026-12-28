"""Request-local intersection of operator, installation and personal MCP grants."""

from dataclasses import dataclass, replace
import json
import re
from uuid import UUID

from core.config import get_settings

from .mcp_boundary import MCPError
from . import mcp_profiles
from .mcp_org import scoped_mcp_database
from .mcp_profiles import ManagedProfile


@dataclass(frozen=True, slots=True)
class _Identity:
    org_id: str
    user_id: str
    instance_id: str
    profile_id: str
    profile_version: str
    credential_version: int
    digest: str
    name: str
    remote_name: str


@dataclass(frozen=True, slots=True)
class ManagedRead(_Identity):
    """Read authority cannot be reused for mutations."""


@dataclass(frozen=True, slots=True)
class ManagedWrite(_Identity):
    revision: int
    snapshot_digest: str
    status_digest: str
    status_name: str
    status_remote_name: str
    contract: str


def personal_read_scope(context, binding: _Identity | None = None) -> bool:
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


def _grants(org_id, user_id, *, write):
    settings = get_settings()
    if (settings.mcp_connectors_enabled is not True or settings.mcp_management_enabled is not True
            or not _identity(org_id) or not _identity(user_id)):
        return set()
    raw = getattr(settings, "mcp_write_grants_json", "[]") if write else settings.mcp_read_grants_json
    rows = json.loads(raw, object_pairs_hook=_unique_object)
    fields = _GRANT_FIELDS | {"status_digest", "contract"} if write else _GRANT_FIELDS
    grants = {}
    for row in rows if isinstance(rows, list) else ():
        if (not isinstance(row, dict) or row.keys() != fields
                or row["org_id"] != org_id or row["user_id"] != user_id
                or not _identity(row["instance_id"]) or not _version(row["credential_version"])
                or not _digest(row["profile_version"]) or not _digest(row["digest"])):
            continue
        if write and (row["contract"] != "operation-v1" or not _digest(row["status_digest"])
                      or row["status_digest"] == row["digest"]):
            continue
        key = (row["instance_id"], row["profile_version"], row["credential_version"], row["digest"])
        # Ambiguous pairings cannot select a reconciliation tool.
        grants[key] = row if grants.get(key, row) == row else None
    return grants


_STATUS_SCHEMA = {"type": "object", "properties": {"operation_id": {"type": "string"}},
                  "required": ["operation_id"], "additionalProperties": False}


def _write_pair(row, tool, grant):
    hints = tool.get("annotations", {})
    if (hints.get("readOnlyHint") is not False or hints.get("idempotentHint") is not True
            or grant["status_digest"] not in row["approved"]):
        return None
    status, = [t for t in row["tools"] if t["digest"] == grant["status_digest"]]
    status_hints = status.get("annotations", {})
    if (status_hints.get("readOnlyHint") is not True or status_hints.get("destructiveHint") is True
            or status.get("input_schema") != _STATUS_SCHEMA):
        return None
    for key in ("digest", "name", "remote_name"):
        if (not isinstance(status[key], str) or not status[key] or status[key] == tool[key]
                or sum(t[key] in (status[key], tool[key]) for t in row["tools"]) != 2):
            return None
    return status


def _candidates(db, org_id, user_id, *, write=False):
    grants = _grants(org_id, user_id, write=write)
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
                grant = grants.get((row["instance_id"], profile.profile_version, row["credential_version"], digest))
                if not grant or digest not in row["approved"]:
                    continue
                if not all(isinstance(tool.get(k), str) and tool[k] for k in ("name", "remote_name")):
                    continue
                identity = (org_id, user_id, row["instance_id"], profile.profile_id,
                            profile.profile_version, row["credential_version"], digest,
                            tool["name"], tool["remote_name"])
                if write:
                    status = _write_pair(row, tool, grant)
                    if not status:
                        continue
                    binding = ManagedWrite(*identity, row["revision"], row["snapshot_digest"],
                                           status["digest"], status["name"], status["remote_name"], grant["contract"])
                else:
                    hints = tool.get("annotations", {})
                    if hints.get("readOnlyHint") is False or hints.get("destructiveHint") is True:
                        continue
                    binding = ManagedRead(*identity)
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
                data = _recheck(scoped, row, current, include_material)
                if include_material:
                    data = dict(data, snapshot=_snapshot(row))
                return profile, data
    except Exception:
        pass
    raise MCPError("MCP_AUTH_FAILED")


def _snapshot(row):
    return dict(snapshot_digest=row["snapshot_digest"], tools=row["tools"])


def _checked_writes(db, org_id, user_id):
    """405 checks active identity and credential expiry without disclosing material."""
    from dataclasses import asdict
    for scoped, row, profile, binding, tool in _candidates(db, org_id, user_id, write=True):
        try:
            data = scoped.rpc("api_mcp_write_check", {"p_binding": asdict(binding)}).execute().data
            if data == {"credential_version": binding.credential_version} and _version(data["credential_version"]):
                yield binding, tool, profile, row
        except Exception:
            continue


def managed_writes(db, *, org_id: str, user_id: str) -> tuple[tuple[ManagedWrite, dict], ...]:
    try:
        return tuple((binding, tool) for binding, tool, _, _ in _checked_writes(db, org_id, user_id))
    except Exception:
        return ()


def _live_write(db, binding, recovery):
    """Only reconciliation may survive a disable/enable cycle with identical reviewed facts."""
    if (type(binding) is not ManagedWrite or type(recovery) is not bool
            or not _version(binding.revision) or not _version(binding.credential_version)):
        raise MCPError("MCP_AUTH_FAILED")
    try:
        for current, _, profile, row in _checked_writes(db, binding.org_id, binding.user_id):
            if (current == binding or (recovery and current.revision > binding.revision
                                       and replace(current, revision=binding.revision) == binding)):
                return current, profile, row
    except Exception:
        pass
    raise MCPError("MCP_AUTH_FAILED")


def write_access(db, binding: ManagedWrite, *, recovery: bool = False) -> ManagedProfile:
    return _live_write(db, binding, recovery)[1]


def write_snapshot(db, binding: ManagedWrite):
    _, profile, row = _live_write(db, binding, False)
    return profile, _snapshot(row)


def current_write_binding(db, binding: ManagedWrite) -> ManagedWrite:
    """For status checks only. Never refresh the revision presented for approval."""
    return _live_write(db, binding, True)[0]
