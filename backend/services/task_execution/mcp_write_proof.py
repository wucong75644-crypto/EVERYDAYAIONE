"""Verify a native operation against its own write journal and current personal grant."""
from dataclasses import replace
from uuid import UUID

from .contracts import Artifact, TaskError
from .reducer import digest


def is_mcp_write(operation):
    # Domain routing only. A capability string cannot prove a dispatch or a result.
    return operation.capability.startswith("mcp.write.d")


def verify_receipt(state, operation, proof):
    from services.tools.mcp_grants import ManagedWrite
    try:
        binding = ManagedWrite(**proof["intent"]["binding"])
        UUID(proof["native_id"])
        expected = dict(domain="mcp", operation_id=operation.id, task_id=str(operation.owner_task_id),
                        turn_id=str(operation.owner_turn_id), tool_call_id=operation.invocation_id,
                        args_hash=operation.arguments_sha256, actor_user_id=str(state.actor_user_id),
                        org_id=str(state.org_id), dispatch={"operation_id": operation.id})
        if (any(proof.get(k) != v for k, v in expected.items())
                or binding.user_id != expected["actor_user_id"] or binding.org_id != expected["org_id"]
                or binding.name != operation.tool_name or "mcp.write.d" + binding.digest != operation.capability):
            raise ValueError()
        response = proof["response"]
        if proof["phase"] == "dispatched" and response is None:
            return binding, "unknown"
        if (proof["phase"] != "returned" or response["state"] not in ("accepted", "completed", "failed")
                or response != {"operation_id": operation.id, "state": response["state"]}):
            raise ValueError()
        return binding, response["state"]
    except (KeyError, ValueError, TypeError, AttributeError):
        raise TaskError("TASK_NATIVE_WRITE_PROOF_UNCONFIRMED") from None


def current_spec(state, operation, proof, context):
    """Reopening never follows an ID into another installation or a different credential."""
    from core.database import get_db
    from services.tools.mcp_grants import managed_writes, personal_read_scope
    from services.tools.mcp_spec import managed_write_spec
    from services.tools.registry import ToolRegistry
    from services.tools.policy import ToolPolicy
    original, observed = verify_receipt(state, operation, proof)
    if (personal_read_scope(context, original) and context.conversation_id == str(state.conversation_id)
            and context.feature_flags.get("mcp_connectors_enabled") is True
            and not context.authorization_snapshot.get("access_denied_reason")):
        for binding, tool in managed_writes(get_db(), org_id=original.org_id, user_id=original.user_id):
            if (binding.revision >= original.revision
                    and binding == replace(original, revision=binding.revision)):
                spec = managed_write_spec(binding, tool)
                registry = ToolRegistry([spec])
                if registry.check_access(spec.name, context, policy=ToolPolicy(registry)).allowed:
                    return spec, observed
    raise TaskError("TASK_NATIVE_WRITE_SCOPE_DENIED")


def receipt_artifact(state, operation, proof, *, owner_task_id):
    binding, observed = verify_receipt(state, operation, proof)
    if (operation.status != "completed" or observed != "completed"
            or operation.receipt_ref != "mcp:" + operation.id):
        raise TaskError("TASK_NATIVE_WRITE_PROOF_UNCONFIRMED")
    body = dict(proof["response"], instance_id=binding.instance_id, digest=binding.digest)
    return Artifact(id="mcp-receipt-" + operation.id[:32], kind="receipt", reference=operation.receipt_ref,
                    sha256=digest(body), source_task_id=operation.owner_task_id, source_call_id=operation.invocation_id,
                    step_id=operation.step_id, delivery_task_id=owner_task_id,
                    validations=("artifact.exists", "native.mcp.receipt")), body
