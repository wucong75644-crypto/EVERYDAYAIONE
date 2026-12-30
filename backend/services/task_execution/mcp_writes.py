"""One Actor reservation, one dispatch claim, then only original-order lookups."""
import asyncio
from contextvars import ContextVar
from dataclasses import asdict, replace
from uuid import UUID

from services.agent.agent_result import AgentResult
from services.conversation_state import ConversationStopRequested, ConversationPauseRequested
from services.tools.execution import ToolExecutionService
from services.tools.mcp_boundary import MCPError
from services.tools.policy import ToolCall, ToolPolicy, _digest
from services.tools.result import ToolResult, UncertainToolInvocationError
from services.tools.spec import thaw
from .contracts import TaskError
from .mcp_write_proof import current_spec, is_mcp_write, verify_receipt
from .model_directed import operation_binding
from .operation_store import TaskOperationPersistenceError
from .reducer import digest
from .scheduled_operations import ScheduledOperationLifecycle

_pending = ContextVar("mcp_write_lifecycle", default=None)
_STATUS = {"accepted": "accepted", "completed": "completed", "failed": "failed_after_dispatch",
           "unknown": "uncertain", "not_dispatched": "failed_before_dispatch"}


def _result(operation_id, observed):
    text = {
        "accepted": "服务已受理，尚未完成。请核对原单，不要重新提交。",
        "completed": "原单已完成。",
        "failed": "原单已失败。请核实失败原因，不要自动重发。",
        "unknown": "服务可能已收到请求，原单状态待核实。请勿重复提交。",
        "not_dispatched": "未派发。请核对当前权限和批准范围。",
    }[observed]
    failed = observed in {"failed", "not_dispatched"}
    return AgentResult(text, status="error" if failed else "success", error_message=text if failed else "",
                       metadata={"mcp_operation": {"operation_id": operation_id, "state": observed},
                                 "completed": observed == "completed", "retryable": False,
                                 "submission_state": "acceptance_unknown" if observed == "unknown" else observed})


async def _exchange(store, operation, spec, context, *, arguments=None, binding_digest=None, context_provider=None):
    from core.database import get_db
    from services.tools.mcp_grants import write_access, personal_read_scope
    from services.tools.mcp_org import scoped_mcp_database
    from services.tools.mcp_write_remote import exchange
    binding = spec.managed_write
    recovery = binding_digest is None
    if (not personal_read_scope(context, binding) or context.task_id != str(store.task_id)
            or operation.tool_name != spec.name or operation.capability != spec.capability
            or context.execution_mode != "interactive" or context.permission_mode == "plan"):
        raise MCPError("MCP_AUTH_FAILED")
    db = scoped_mcp_database(get_db(), org_id=binding.org_id, actor_user_id=binding.user_id)
    await asyncio.to_thread(write_access, db, binding)
    ToolExecutionService.check_lifetime(context, context.task_deadline)
    params = dict(p_task_id=str(store.task_id), p_execution_token=str(store.execution_token),
                  p_operation_id=operation.id, p_binding=asdict(binding), p_binding_digest=binding_digest)

    def material_for(mode):
        value = db.rpc("api_mcp_write_material", dict(params, p_mode=mode)).execute().data
        fields = {"credential_version", "envelope"}
        if mode != "handshake":
            fields.add("dispatch_token")
        if (not isinstance(value, dict) or value.keys() != fields
                or type(value["credential_version"]) is not int
                or value["credential_version"] != binding.credential_version
                or not isinstance(value["envelope"], dict)):
            raise MCPError("MCP_AUTH_FAILED")
        return value

    material = await asyncio.to_thread(material_for, "status" if recovery else "handshake")
    token = str(UUID(material["dispatch_token"])) if recovery else None
    claimed = False

    async def before_send():
        # Only the final connected write can claim the order. A lost commit reply
        # consumes this attempt too. Recovery will inspect the original journal.
        nonlocal claimed, token
        if claimed or recovery:
            raise MCPError("MCP_AUTH_FAILED")
        claimed = True
        ToolExecutionService.check_lifetime(context, context.task_deadline)
        dispatch = await asyncio.to_thread(material_for, "dispatch")
        ToolExecutionService.check_lifetime(context, context.task_deadline)
        if dispatch["envelope"] != material["envelope"]:
            raise MCPError("MCP_AUTH_FAILED")
        token = str(UUID(dispatch["dispatch_token"]))

    ToolExecutionService.check_lifetime(context, context.task_deadline)
    reply = await exchange(db=db, spec=spec, context=context, context_provider=context_provider or (lambda _: context),
                           call_id=context.call_id, arguments={} if recovery else arguments, operation_id=operation.id,
                           envelope=material["envelope"], recovery=recovery, before_send=None if recovery else before_send)
    if (token is None or not isinstance(reply, dict) or reply.get("state") not in ("accepted", "completed", "failed")
            or reply != {"operation_id": operation.id, "state": reply["state"]}):
        raise MCPError("MCP_RESULT_INVALID")
    recorded = await asyncio.to_thread(lambda: db.rpc("api_mcp_write_response", {
        "p_operation_id": operation.id, "p_dispatch_token": token, "p_state": reply["state"],
    }).execute().data)
    if recorded != {"outcome": "recorded"}:
        raise MCPError("MCP_RESULT_INVALID")
    return reply["state"]


async def execute_write(spec, arguments, call_id, context, context_provider):
    """Entered synchronously by the dispatcher. Neither a spec nor a call ID is a permit."""
    life = _pending.get()
    _pending.set(None)
    if (life is None or life.issuer is not asyncio.current_task() or life.call.call_id != call_id
            or life.registry.get(life.call.name) != spec or life.operation.arguments_sha256 != digest(arguments)
            or context.conversation_id != life.context.conversation_id or context.task_id != life.context.task_id):
        raise MCPError("MCP_AUTH_FAILED")
    life.issuer = None
    try:
        life.observed = await _exchange(life.operation_store(), life.operation, spec, context,
                                        arguments=arguments, binding_digest=life.approval, context_provider=context_provider)
    except (ConversationStopRequested, ConversationPauseRequested):
        raise
    except Exception:
        # An exception says nothing about whether the original operation was received.
        proof = await life.operation_store().native_write_receipt(
            life.runtime.task_execution_state, life.operation.id, allow_missing=True)
        life.observed = "not_dispatched" if proof is None else verify_receipt(
            life.runtime.task_execution_state, life.operation, proof)[1]
    return _result(life.operation.id, life.observed)


class MCPOperationLifecycle(ScheduledOperationLifecycle):
    issuer = None
    observed = "unknown"

    def verify(self, call, decision):
        if (not self._enabled(decision) or decision.operation != "business_write"
                or decision.outcome != "allow" or decision.confirmation_binding is None):
            raise PermissionError("TASK_OPERATION_ACTOR_REQUIRED")
        current = operation_binding(self.runtime.task_execution_state, call)
        if self.binding is not None and self.binding != current:
            raise TaskError("TASK_WRITE_BINDING_CHANGED")
        self.binding = current
        if not hasattr(self.runtime, "task_operation_lock"):
            self.runtime.task_operation_lock = asyncio.Lock()

    async def begin_write(self, call):
        step, key, version = self.binding
        try:
            write = await self.operation_store().begin(self.runtime.task_execution_state, step_id=step, effect_key=key,
                                                       effect_version=version, call=call, registry=self.registry)
        except TaskOperationPersistenceError:
            raise ConversationStopRequested("task_operation_commit_unconfirmed") from None
        self.adopt(write)
        return write

    async def replay(self, call, context, decision):
        if decision.outcome not in {"allow", "require_confirmation"}:
            raise PermissionError("TASK_OPERATION_ACTOR_REQUIRED")
        self.verify(call, replace(decision, outcome="allow"))
        _, key, version = self.binding
        async with self.runtime.task_operation_lock:
            state = self.runtime.task_execution_state
            operation = next((op for op in state.operations if op.effect_key == key and op.effect_version == version), None)
            if operation is None:
                if self.recovery_only:
                    raise UncertainToolInvocationError("ACTOR_RECOVERY_UNRECORDED_EFFECT")
                return None
            if (operation.step_id != self.binding[0] or operation.arguments_sha256 != digest(thaw(call.arguments))
                    or operation.tool_name != call.name or operation.capability != self.registry.require(call.name).capability):
                raise TaskError("TASK_EFFECT_ARGUMENTS_CHANGED")
            write, result = await recover(self.operation_store(), state, operation, context, decision)
            if write is not None:
                self.adopt(write)
            return result.reused(call=call, context=context, decision=decision, replayed=True)

    async def begin(self, call, context, decision):
        self.verify(call, decision)
        if self.recovery_only or decision.reason != "confirmed":
            raise PermissionError("TASK_OPERATION_ACTOR_REQUIRED")
        async with self.runtime.task_operation_lock:
            self.check_task_lifetime(context)
            write = await self.begin_write(call)
            self.check_task_lifetime(context)
            if write.outcome != "execute":
                raise UncertainToolInvocationError("TASK_OPERATION_RECONCILIATION_REQUIRED")
            self.operation, self.call = write.operation, call
            self.approval = _digest(asdict(decision.confirmation_binding))
            self.issuer = asyncio.current_task()
            _pending.set(self)
            # The dispatcher must consume this permit before the next event-loop turn.
            asyncio.get_running_loop().call_soon(setattr, self, "issuer", None)

    async def complete(self, result):
        self.issuer = None
        async with self.runtime.task_operation_lock:
            try:
                self.adopt(await self.operation_store().reconcile_mcp(
                    self.runtime.task_execution_state, self.operation, result, _STATUS[self.observed]))
            except (TaskOperationPersistenceError, TaskError):
                raise ConversationStopRequested("task_operation_commit_unconfirmed") from None


async def recover(store, state, operation, context, decision=None):
    """Rebuild the producer evidence even when the first response was never checkpointed."""
    from services.tools.mcp_audit import decorate_result
    from services.tools.registry import ToolRegistry
    proof = await store.native_write_receipt(state, operation.id, allow_missing=True)
    context = replace(context, call_id=operation.invocation_id)
    if proof is None:
        if operation.status != "reserved" or decision is None:
            raise TaskError("TASK_NATIVE_WRITE_PROOF_UNCONFIRMED")
        # SQL rechecks absence under the original fence before this can be reported.
        spec, observed = None, "not_dispatched"
    else:
        spec, observed = await asyncio.to_thread(current_spec, state, operation, proof, context)
        if decision is None:
            decision = ToolPolicy(ToolRegistry([spec])).decide(spec.name, context, {})
        if observed in ("unknown", "accepted"):
            try:
                observed = await _exchange(store, operation, spec, context)
            except ConversationPauseRequested:
                raise
            except Exception:
                # A lookup timeout cannot downgrade a prior acceptance or prove a rejection.
                proof = await store.native_write_receipt(state, operation.id)
                spec, observed = await asyncio.to_thread(current_spec, state, operation, proof, context)
    producer = replace(context, task_id=str(operation.owner_task_id))
    result = ToolResult.wrap(_result(operation.id, observed), context=producer, decision=decision,
                             call=ToolCall(operation.invocation_id, operation.tool_name, {}))
    result = decorate_result(result, spec)
    result = replace(result, audit={**result.audit, "args_hash": operation.arguments_sha256})
    write = None
    if operation.status != _STATUS[observed]:
        write = await store.reconcile_mcp(state, operation, result, _STATUS[observed])
    return write, replace(result, audit={"origin": result.audit})


async def recover_pending(runtime, prepared, store):
    """On Actor handoff, inspect each pre-existing order once, without another model turn."""
    provider = getattr(runtime, "task_result_context_provider", None)
    for op in runtime.task_execution_state.operations:
        if not is_mcp_write(op) or op.status not in {"accepted", "uncertain", "reserved"}:
            continue
        try:
            context = await provider() if provider else prepared.execution_context
            write, _ = await recover(store, runtime.task_execution_state, op, context)
        except TaskError:
            # Scope or version no longer available. Do not disturb independent results.
            continue
        except TaskOperationPersistenceError:
            raise ConversationStopRequested("task_operation_reconciliation_unconfirmed") from None
        if write is not None and write.state != runtime.task_execution_state:
            runtime.task_execution_state = write.state
            runtime.committed_task_execution_revision = write.state.revision
            runtime.replay_save_sequence += 1
