"""Controlled executor; ToolPolicy must approve before this boundary is entered."""
import asyncio
from dataclasses import replace

from .mcp_allowlist import CONNECTOR_ID, TOOLS
from .mcp_boundary import MCPError, normalize_result
from .mcp_client import MCPClient, bounded_operation
from .spec import freeze, thaw


class MCPExecutor:
    def __init__(self, context_provider, db_provider=None):
        self._context_provider = context_provider
        self._db_provider = db_provider

    async def execute(self, spec, arguments, call_id):
        context = self._context_provider(call_id)
        if context.feature_flags.get("mcp_connectors_enabled") is not True:
            raise MCPError("MCP_FEATURE_DISABLED")
        if getattr(spec, "managed_write", None) is not None:
            from services.task_execution.mcp_writes import execute_write
            return await execute_write(spec, thaw(freeze(arguments)), call_id, context, self._context_provider)
        if getattr(spec, "managed_read", None) is not None:
            timeout = min(5.0, context.budget.remaining) if context.budget is not None else 5.0
            return await bounded_operation(
                self._managed(context, spec, thaw(freeze(arguments)), call_id),
                timeout=timeout, cancellation=context.cancellation,
            )
        if context.feature_flags.get("mcp_connector_test_readonly_enabled") is not True:
            raise MCPError("MCP_CONNECTOR_DISABLED")
        reviewed = next((t for t in TOOLS.values() if t.name == spec.name), None)
        if reviewed is None or spec != reviewed.spec():
            raise MCPError("MCP_TOOL_NOT_ALLOWLISTED")
        if arguments != {"record_id": "sample"}:
            raise MCPError("MCP_ARGUMENTS_INVALID")
        if self._db_provider is None or not context.org_id or not context.actor_user_id:
            raise MCPError("MCP_CREDENTIAL_UNAVAILABLE")
        from .mcp_org import connector_is_enabled, record_connector_health, resolve_org_bearer_token
        db = self._db_provider()
        if not connector_is_enabled(
            db, context.org_id, actor_user_id=context.actor_user_id,
        ):
            raise MCPError("MCP_CONNECTOR_DISABLED")
        try:
            token = resolve_org_bearer_token(
                db, org_id=context.org_id, actor_user_id=context.actor_user_id,
            )
        except MCPError as error:
            await asyncio.to_thread(
                record_connector_health, db, org_id=context.org_id,
                actor_user_id=context.actor_user_id,
                status="error", error_code=error.code,
            )
            raise
        timeout = min(5.0, context.budget.remaining) if context.budget is not None else 5.0

        async def operation():
            client = MCPClient(CONNECTOR_ID, bearer_token=token)
            async with client.session():
                await client.health()
                discovered = await client.discover()
                if spec not in discovered:
                    raise MCPError("MCP_SCHEMA_NOT_REVIEWED")
                # Recheck immediately before the only remote tool call so an
                # administrator's disable takes effect while handshake work is
                # in flight.
                if not connector_is_enabled(
                    db, context.org_id, actor_user_id=context.actor_user_id,
                ):
                    raise MCPError("MCP_CONNECTOR_DISABLED")
                result = await client.request("tools/call", {"name": reviewed.remote_name,
                    "arguments": thaw(arguments), "_meta": {"invocation_id": call_id}})
                return normalize_result(result, redact_values=(token,))

        try:
            result = await bounded_operation(
                operation(), timeout=timeout, cancellation=context.cancellation,
            )
        except asyncio.CancelledError:
            await asyncio.to_thread(
                record_connector_health, db, org_id=context.org_id,
                actor_user_id=context.actor_user_id,
                status="error", error_code="MCP_CANCELLED",
            )
            raise
        except Exception as error:
            code = getattr(error, "code", None)
            if code == "MCP_CONNECTOR_DISABLED":
                raise
            allowed = {
                "MCP_AUTH_FAILED", "MCP_CREDENTIAL_UNAVAILABLE", "MCP_HEALTH_FAILED",
                "MCP_REMOTE_ERROR", "MCP_PROTOCOL_ERROR", "MCP_RESULT_INVALID",
                "MCP_SCHEMA_NOT_REVIEWED", "MCP_TIMEOUT", "MCP_TOOL_ERROR",
                "MCP_UNAVAILABLE",
            }
            await asyncio.to_thread(
                record_connector_health, db, org_id=context.org_id,
                actor_user_id=context.actor_user_id,
                status="error", error_code=code if code in allowed else "MCP_REMOTE_ERROR",
            )
            raise
        else:
            await asyncio.to_thread(
                record_connector_health, db, org_id=context.org_id,
                actor_user_id=context.actor_user_id,
                status="ready",
            )
            return result

    async def _managed(self, context, spec, arguments, call_id):
        from .mcp_grants import read_access
        from .mcp_profiles import open_credential
        from .mcp_read_result import normalize_read_result
        from .mcp_remote import _inspect
        from .mcp_catalog_proof import CatalogProof
        from .mcp_spec import ManagedSpec, managed_spec
        from .policy import ToolPolicy
        from .registry import ToolRegistry

        if (type(spec) is not ManagedSpec or self._db_provider is None
                or not call_id or context.call_id not in (None, call_id)):
            raise MCPError("MCP_AUTH_FAILED")
        binding = spec.managed_read
        registry = ToolRegistry([spec])
        policy = ToolPolicy(registry)

        def check_actor(current):
            if (current.actor_user_id != binding.user_id or current.org_id != binding.org_id
                    or current.task_id != context.task_id or current.call_id not in (None, call_id)
                    or current.conversation_id != context.conversation_id
                    or current.context_scope != context.context_scope
                    or current.workspace_owner_id != context.workspace_owner_id
                    or not registry.check_access(spec.name, current, policy=policy).allowed):
                raise MCPError("MCP_AUTH_FAILED")

        check_actor(context)
        if not isinstance(arguments, dict) or spec.argument_error(arguments):
            raise MCPError("MCP_ARGUMENTS_INVALID")
        db = self._db_provider()
        profile, material = await asyncio.to_thread(read_access, db, binding, include_material=True)
        scope = dict(profile=profile, org_id=binding.org_id, user_id=binding.user_id,
                     instance_id=binding.instance_id, credential_version=binding.credential_version)
        try:
            token = await asyncio.to_thread(open_credential, material["envelope"], **scope)
        except Exception:
            raise MCPError("MCP_CREDENTIAL_UNAVAILABLE") from None

        async def authorize():
            check_actor(self._context_provider(call_id))
            live, _ = await asyncio.to_thread(read_access, db, binding)
            if live != profile:
                raise MCPError("MCP_AUTH_FAILED")

        def prepare_call(review):
            try:
                rows = review["tools"]
                target, = [row for row in rows if row["remote_name"] == binding.remote_name]
                if managed_spec(binding, target) != spec:
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                raise MCPError("MCP_SCHEMA_NOT_REVIEWED") from None
            return {"name": binding.remote_name, "arguments": arguments}

        catalog = CatalogProof(scope, material.get("snapshot"))
        raw, session_id = await _inspect(profile, token, True, authorize,
                                         prepare_call=prepare_call, catalog=catalog)
        result = normalize_read_result(raw, spec=spec, context=replace(context, call_id=call_id),
                                       arguments=arguments, redact_values=(token, profile.endpoint, session_id))
        await authorize()
        return result
