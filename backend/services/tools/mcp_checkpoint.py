"""MCP result snapshots in Actor checkpoints; never an execution permission."""
import re

from .mcp_allowlist import TOOLS
from .result_payload import encode_result, validate_payload

MAX_INVOCATIONS = 64


def _inline_allowed(audit):
    # Only the built-in synthetic connector has a public inline result.
    # Personal reads and writes share the same opaque marker format.
    return (isinstance(audit, dict) and "credential_version" not in audit
            and any(tool.reviewed_read_only_safe and tool.name == audit.get("tool_name")
                    for tool in TOOLS.values()))


def restore_invocations(replay_context, runtime):
    rows = (replay_context or {}).get("mcp_invocations", [])
    if not isinstance(rows, list) or len(rows) > MAX_INVOCATIONS:
        raise ValueError("MCP_CHECKPOINT_INVALID")
    validate_payload(rows)
    saved = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"task_id", "turn_id", "tool_call_id", "result"}
                or row["task_id"] != runtime.task_id or row["turn_id"] != runtime.turn_id
                or not isinstance(row["tool_call_id"], str) or not row["tool_call_id"]
                or row["tool_call_id"] in saved):
            raise ValueError("MCP_CHECKPOINT_INVALID")
        # Managed data lives only in the fenced ledger. This fingerprint is
        # non-authoritative and cannot be consumed as a result or permission.
        if isinstance(row["result"], dict) and set(row["result"]) == {"managed_fingerprint"}:
            fingerprint = row["result"]["managed_fingerprint"]
            if not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-f]{64}", fingerprint):
                raise ValueError("MCP_CHECKPOINT_INVALID")
            saved[row["tool_call_id"]] = row
            continue
        extension = row["result"].get("tool_result") if isinstance(row["result"], dict) else None
        audit = extension.get("audit") if isinstance(extension, dict) else None
        if (not _inline_allowed(audit)
                or audit.get("tool_call_id") != row["tool_call_id"]
                or audit.get("task_id") != runtime.task_id
                or audit.get("conversation_id") != runtime.conversation_id):
            raise ValueError("MCP_CHECKPOINT_INVALID")
        saved[row["tool_call_id"]] = row
    # These are carried for review/recovery; replay uses the current-policy gated
    # persistent invocation store, never the checkpoint to authorize another call.
    return saved


def remember_invocation(runtime, result):
    audit = result.audit.get("origin", result.audit)
    if not _inline_allowed(audit):
        from services.task_execution.reducer import digest
        if not audit.get("credential_version"):
            return
        from services.tool_invocation_store import hash_tool_arguments
        from .spec import thaw
        fingerprint = digest([runtime.task_id, runtime.turn_id, runtime.conversation_id,
                              audit["tool_call_id"], audit["actor_user_id"], audit["org_id"],
                              audit["connector_id"], audit["capability"], audit["profile_version"],
                              audit["credential_version"], audit["tool_name"], audit["remote_tool_name"],
                              audit.get("args_hash") or hash_tool_arguments(thaw(audit["args"])),
                              audit["result_sha256"]])
        payload = {"managed_fingerprint": fingerprint}
    else:
        payload = encode_result(result)
    row = {"task_id": runtime.task_id, "turn_id": runtime.turn_id,
           "tool_call_id": result.audit["tool_call_id"], "result": payload}
    proposed = dict(runtime.mcp_invocations)
    proposed[row["tool_call_id"]] = row
    runtime.mcp_invocations = restore_invocations({"mcp_invocations": list(proposed.values())}, runtime)
