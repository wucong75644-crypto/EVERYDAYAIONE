"""Immutable embedded result, sealed to its original invocation. No remote fetch."""
from dataclasses import asdict
import json
import re
import time
from uuid import UUID

from services.configuration.envelope import LocalKEKProvider, SecretEnvelope
from services.configuration.material_service import SecretMaterialService
from services.tool_invocation_store import DatabaseToolInvocationStore

from .context import ToolContext
from .mcp_audit import verify_managed_replay
from .mcp_boundary import MCPError
from .mcp_grants import managed_tools, read_access
from .mcp_org import scoped_mcp_database
from .mcp_read_result import _check_public, _hash, _reference, _require
from .mcp_spec import managed_spec
from .policy import ToolCall, ToolPolicy
from .registry import ToolRegistry
from .result_payload import restore_result


def _aad(origin, descriptor):
    return dict(scope_kind="user", scope_id=origin["user_id"],
                secret_name="result." + _hash([origin, descriptor]))


def seal_resource(resource, origin, redact_values):
    _require(isinstance(resource, dict) and resource.keys() == {"uri", "text", "mimeType", "expiresAt"}
             and resource["mimeType"] == "text/plain" and origin["conversation_id"])
    text = resource["text"]
    _require(isinstance(text, str) and text.strip() and len(text.encode()) <= 8192)
    _check_public(text, redact_values)
    ref = _reference(resource, origin)
    try:
        task = UUID(origin["task_id"]).hex
        selector = _hash(origin["call_id"])[:16]
        descriptor = dict(name="result.txt", expires_at=ref["expires_at"],
                          ref=f"mcp-file-{task}-{selector}" + _hash([ref, text])[:48])
        service = SecretMaterialService(LocalKEKProvider.from_environment())
        record = service.encrypt_payload(**_aad(origin, descriptor), payload_version=1, payload={"text": text})
        return descriptor, asdict(record)
    except Exception:
        raise MCPError("MCP_RESULT_INVALID") from None


def result_files(result):
    from .result import ToolResult
    if (isinstance(result, ToolResult) and result.kind == "agent" and result.status == "success"
            and result.execution.status == "succeeded" and not result.execution.cancelled
            and result.metadata.get("mcp_read") and result.metadata.get("mcp_embedded")):
        return json.loads(result.raw.summary)["resources"]
    return None


def load_result_file(db, ref, *, org_id, user_id, task_id=None, conversation_id, call_id):
    """Web uses an authenticated owner. Channel sends additionally bind their exact source."""
    try:
        match = re.fullmatch(r"mcp-file-([a-f0-9]{32})-([a-f0-9]{16})[a-f0-9]{48}", ref)
        task = str(UUID(match[1]))
        scoped = scoped_mcp_database(db, org_id=org_id, actor_user_id=user_id)
        owner = (scoped.table("tasks").select("conversation_id,turn_id")
                 .eq("id", task).eq("org_id", org_id).eq("user_id", user_id).single().execute().data)
        conversation, turn = str(owner["conversation_id"]), str(owner["turn_id"])
        key = call_id
        _require(key and _hash(key)[:16] == match[2] and conversation == conversation_id
                 and (task_id is None or task_id == task))
        row = DatabaseToolInvocationStore(scoped).lookup(
            task_id=task, conversation_id=conversation, turn_id=turn, tool_call_id=key,
        )
        _require(row["status"] == "succeeded")
        binding, tool = next((b, t) for b, t in managed_tools(db, org_id=org_id, user_id=user_id)
                             if b.name == row["tool_name"])
        spec = managed_spec(binding, tool)
        context = ToolContext(actor_user_id=user_id, workspace_owner_id=user_id, org_id=org_id,
                              context_scope="user", personal_context_allowed=True, agent_domain="general",
                              permission_mode="ask", execution_mode="interactive", task_id=task,
                              call_id=key, conversation_id=conversation, feature_flags={"mcp_connectors_enabled": True})
        # No call is executed. Compare persisted argument evidence with the ledger hash.
        decision = ToolPolicy(ToolRegistry([spec])).decide(spec.name, context, {})
        _require(decision.outcome == "allow")
        result = restore_result(row["result"], call=ToolCall(key, spec.name, {}), context=context, decision=decision)
        _require(verify_managed_replay(result, spec=spec, context=context, call_id=key, arguments_hash=row["args_hash"])
                 and result.audit["origin"]["invocation_status"] == "succeeded")
        descriptor, = result_files(result)
        _require(descriptor["ref"] == ref)
        record = SecretEnvelope(**result.metadata["mcp_embedded"])
        service = SecretMaterialService(LocalKEKProvider.from_environment())
        data = service.decrypt_payload(record, **_aad(result.metadata["mcp_read"], descriptor))
        read_access(db, binding)
        _require(descriptor["expires_at"] > time.time())
        return data["text"].encode("utf-8")
    except Exception:
        raise MCPError("MCP_AUTH_FAILED") from None
