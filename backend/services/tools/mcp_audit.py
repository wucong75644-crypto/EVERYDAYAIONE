"""Allowlisted, token-free MCP identity facts for invocation audit payloads."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace


def connector_facts(spec):
    if spec is None or spec.executor_type != "mcp":
        return None
    from .mcp_allowlist import CONNECTOR_ID, REMOTE_TOOL_NAME, TOOLS

    from .mcp_spec import ManagedSpec, ManagedWriteSpec, managed_binding
    binding = managed_binding(spec)
    if binding is not None:
        prefix = "mcp.write.d" if isinstance(spec, ManagedWriteSpec) else "mcp.read.d"
        if (not isinstance(spec, (ManagedSpec, ManagedWriteSpec)) or binding.name != spec.name
                or spec.capability != prefix + binding.digest
                or spec.replay_requirement != "record_required"):
            return None
        return dict(connector_id=binding.instance_id, capability=binding.digest,
                    remote_tool_name=binding.remote_name, replay_requirement=spec.replay_requirement,
                    credential_version=binding.credential_version, profile_version=binding.profile_version)
    reviewed = TOOLS.get(REMOTE_TOOL_NAME)
    if reviewed is None or spec != reviewed.spec():
        return None
    return {
        "connector_id": CONNECTOR_ID,
        "capability": spec.capability,
        "remote_tool_name": reviewed.remote_name,
        "replay_requirement": spec.replay_requirement,
    }


def _result_digest(result):
    value = result.raw
    if result.kind == "agent":
        from .result_payload import _agent_value, _JSONBoundary
        value = _agent_value(value, _JSONBoundary())
    raw = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_managed_replay(result, *, spec, context, call_id, arguments_hash):
    """Validate the producing invocation after the caller has rechecked current grants."""
    from .mcp_read_result import verify_read_result
    if getattr(spec, "managed_read", None) is None:
        return False
    audit = result.audit.get("origin")
    facts = connector_facts(spec)
    if (not facts or "credential_version" not in facts or not isinstance(audit, dict)
            or not context.task_id or not context.conversation_id or result.kind != "agent"
            or result.model_overrides or result.execution.cancelled or result.execution.cached):
        return False
    expected = dict(facts, tool_name=spec.name, tool_call_id=call_id, args_hash=arguments_hash,
                    actor_user_id=context.actor_user_id, workspace_owner_id=context.workspace_owner_id,
                    task_id=context.task_id, conversation_id=context.conversation_id, org_id=context.org_id,
                    result_sha256=_result_digest(result), status=result.status)
    return (all(audit.get(k) == v for k, v in expected.items())
            and verify_read_result(result.raw, binding=spec.managed_read, context=context,
                                   call_id=call_id, arguments_hash=arguments_hash))


def decorate_result(result, spec):
    facts = connector_facts(spec)
    if facts is None:
        return result
    audit = dict(result.audit)
    audit.update(facts)
    audit["invocation_status"] = result.execution.status
    audit["replayed"] = result.execution.replayed
    audit["result_sha256"] = None
    if result.exception is None:
        audit["result_sha256"] = _result_digest(result)
    if result.error is not None:
        audit["error_code"] = result.error.kind[:80]
        if "credential_version" in facts and result.kind == "agent" and result.status == "error":
            correction = result.raw.metadata.get("mcp_correction")
            if isinstance(correction, dict) and spec.error_case(correction.get("code")):
                audit["error_code"] = "MCP_TOOL_ERROR"
    return replace(result, audit=audit)
