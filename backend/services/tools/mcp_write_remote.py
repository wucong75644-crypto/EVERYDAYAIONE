"""One exchange against the approved operation-v1 write/status pair."""
import asyncio
import re

from .argument_validation import _issues
from .mcp_boundary import MCPError
from .mcp_client import bounded_operation
from .mcp_grants import personal_read_scope, write_access, write_snapshot
from .mcp_profiles import open_credential
from .mcp_remote import _inspect
from .mcp_catalog_proof import CatalogProof
from .mcp_spec import ManagedWriteSpec, managed_write_spec
from .policy import ToolPolicy
from .registry import ToolRegistry


def _pair(review, spec):
    binding = spec.managed_write
    try:
        rows = {row["name"]: row for row in review["tools"]}
        write, status = rows[binding.name], rows[binding.status_name]
        if (review["snapshot_digest"] != binding.snapshot_digest
                or managed_write_spec(binding, write) != spec
                or status["digest"] != binding.status_digest
                or status["remote_name"] != binding.status_remote_name):
            raise ValueError
        return write, status
    except (TypeError, ValueError, KeyError):
        raise MCPError("MCP_SCHEMA_NOT_REVIEWED") from None


def _receipt(raw, operation_id, schema):
    # Only the signed-off structured fields have meaning. A transport success,
    # human-readable text, an error frame or another order proves nothing.
    data = raw.get("structuredContent") if isinstance(raw, dict) else None
    if (not isinstance(data, dict) or raw.get("isError", False) is not False
            or not raw.keys() <= {"isError", "structuredContent", "content", "_meta"}
            or not isinstance(raw.get("content", []), list)
            or data.keys() != {"operation_id", "state"} or data["operation_id"] != operation_id
            or data["state"] not in ("accepted", "completed", "failed")
            or (schema is not None and _issues(data, schema, image_hints=False))):
        raise MCPError("MCP_RESULT_INVALID")
    return data


async def exchange(*, db, spec, context, context_provider, call_id, arguments,
                   operation_id, envelope, recovery, before_send):
    if (type(spec) is not ManagedWriteSpec or type(recovery) is not bool
            or not isinstance(operation_id, str) or not re.fullmatch("[0-9a-f]{64}", operation_id)
            or (not recovery and (not call_id or not isinstance(arguments, dict)
                                  or spec.argument_error(arguments)))):
        raise MCPError("MCP_ARGUMENTS_INVALID")
    if (not recovery and not callable(before_send)) or (recovery and before_send is not None):
        raise MCPError("MCP_AUTH_FAILED")
    binding = spec.managed_write
    registry = ToolRegistry([spec])
    policy = ToolPolicy(registry)

    def check(current):
        from .execution import ToolExecutionService
        ToolExecutionService.check_lifetime(current, current.task_deadline)
        if (not personal_read_scope(current, binding) or current.task_id != context.task_id
                or current.conversation_id != context.conversation_id or current.call_id != call_id
                or current.execution_mode != "interactive" or current.permission_mode != context.permission_mode
                or not registry.check_access(spec.name, current, policy=policy).allowed):
            raise MCPError("MCP_AUTH_FAILED")

    async def operation():
        check(context)
        profile, snapshot = await asyncio.to_thread(write_snapshot, db, binding)
        scope = dict(profile=profile, user_id=binding.user_id, org_id=binding.org_id,
                     instance_id=binding.instance_id, credential_version=binding.credential_version)
        try:
            token = await asyncio.to_thread(open_credential, envelope, **scope)
        except Exception:
            raise MCPError("MCP_CREDENTIAL_UNAVAILABLE") from None

        async def authorize():
            if await asyncio.to_thread(write_access, db, binding) != profile:
                raise MCPError("MCP_AUTH_FAILED")
            check(context_provider(call_id))

        schema = None

        def prepare_call(review):
            nonlocal schema
            write, status = _pair(review, spec)
            schema = (status if recovery else write)["output_schema"]
            if recovery:
                return {"name": binding.status_remote_name, "arguments": {"operation_id": operation_id}}
            return {"name": binding.remote_name, "arguments": arguments, "_meta": {"operation_id": operation_id}}

        raw, _ = await _inspect(profile, token, True, authorize, prepare_call=prepare_call,
                                before_send=before_send, catalog=CatalogProof(scope, snapshot))
        return _receipt(raw, operation_id, schema)

    timeout = min(5.0, context.budget.remaining) if context.budget is not None else 5.0
    return await bounded_operation(operation(), timeout=timeout, cancellation=context.cancellation)
