"""The operation, not the model call or a checkpoint, owns a managed MCP write."""
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.task_execution import mcp_writes
from services.task_execution.contracts import TaskError
from services.task_execution.direct_loop import stage_native_calls
from services.task_execution.mcp_write_proof import receipt_artifact, verify_receipt
from services.task_execution.model_directed import operation_binding, record_calls
from services.task_execution.native_results import lifecycle_for
from services.task_execution.operation_store import OperationWrite
from services.task_execution.reducer import record_operation, reserve_operation
from services.tools import ToolCall, ToolContext, ToolPolicy, ToolRegistry
from services.tools.mcp_boundary import MCPError
from services.tools.mcp_grants import ManagedWrite
from services.tools.mcp_spec import managed_write_spec
from services.tools.result import UncertainToolInvocationError
from services.tools.spec import thaw
from tests.test_model_directed_records import bootstrap


def case():
    b = replace(bootstrap(), org_id=uuid4())
    actor, org = str(b.actor_user_id), str(b.org_id)
    binding = ManagedWrite(org, actor, str(uuid4()), "example", "1"*64, 3, "2"*64, "mcp_" + "b"*40,
                           "update", 6, "3"*64, "4"*64, "mcp_" + "a"*40, "status", "operation-v1")
    spec = managed_write_spec(binding, dict(name=binding.name, remote_name="update", digest=binding.digest,
                                            input_schema={"type": "object", "properties": {"x": {"type": "integer"}}}))
    call = ToolCall("slot", binding.name, {"x": 1})
    ctx = ToolContext(actor_user_id=actor, workspace_owner_id=actor, org_id=org, context_scope="user",
                      personal_context_allowed=True, agent_domain="general", execution_mode="interactive",
                      confirmation_available=True, feature_flags={"mcp_connectors_enabled": True},
                      permission_mode="auto", task_id=str(b.task_id), conversation_id=str(b.conversation_id),
                      call_id=call.call_id)
    registry = ToolRegistry([spec])
    runtime = SimpleNamespace(task_execution_state=None, task_bootstrap=b, replay_save_sequence=0)
    state, errors = stage_native_calls(runtime, SimpleNamespace(execution_context=ctx),
        [{"id": call.call_id, "name": call.name, "arguments": '{"x":1}'}], registry)
    assert not errors and state.steps[0].capability == spec.capability
    runtime.task_execution_state = state
    step, key, version = operation_binding(state, call)
    reserved, operation, _ = reserve_operation(state, expected_revision=state.revision, step_id=step,
        capability=spec.capability, effect_key=key, effect_version=version, arguments=thaw(call.arguments),
        owner_task_id=b.task_id, invocation_id=call.call_id)
    operation = operation.model_copy(update=dict(tool_name=call.name, owner_turn_id=uuid4()))
    reserved = reserved.model_copy(update=dict(operations=(operation,)))
    proof = dict(native_id=str(uuid4()), domain="mcp", operation_id=operation.id, task_id=ctx.task_id,
                 turn_id=str(operation.owner_turn_id), tool_call_id=call.call_id, args_hash=operation.arguments_sha256,
                 actor_user_id=actor, org_id=org, phase="dispatched", intent={"binding": asdict(binding)},
                 dispatch={"operation_id": operation.id}, response=None)
    handler = SimpleNamespace(_actor_runtime=runtime, _actor_turn_id=operation.owner_turn_id, _actor_enabled=True,
                              _actor_execution_token=uuid4(), _actor_invocation_store=object())
    return handler, call, ctx, registry, reserved, operation, proof


def test_same_pending_intent_keeps_its_order_and_changed_target_cannot_reuse_approval():
    _, call, _, registry, reserved, operation, _ = case()
    new = replace(call, call_id="another")
    staged = record_calls(reserved, None, [new], registry)
    assert operation_binding(staged, new)[0] == operation.step_id
    with pytest.raises(TaskError, match="UNRESOLVED"):
        record_calls(reserved, None, [replace(new, arguments={"x": 2})], registry)
    failed = record_operation(reserved, operation.id, owner_task_id=operation.owner_task_id, status="failed_after_dispatch")
    assert failed.operations[0].status == "failed_after_dispatch"


@pytest.mark.parametrize("key", ["domain", "task_id", "actor_user_id", "org_id", "dispatch", "args_hash", "operation_id"])
def test_receipt_requires_exact_identity_and_completion(key):
    _, _, _, _, state, op, proof = case()
    assert verify_receipt(state, op, proof)[1] == "unknown"
    with pytest.raises(TaskError):
        verify_receipt(state, op, {**proof, key: "other"})
    done = record_operation(state, op.id, owner_task_id=op.owner_task_id, status="completed", receipt_ref="mcp:"+op.id)
    proof["phase"] = "returned"
    proof["response"] = {"operation_id": op.id, "state": "accepted"}
    with pytest.raises(TaskError):
        receipt_artifact(done, done.operations[0], proof, owner_task_id=op.owner_task_id)
    proof["response"]["state"] = "completed"
    assert receipt_artifact(done, done.operations[0], proof, owner_task_id=op.owner_task_id)[0].kind == "receipt"


@pytest.mark.asyncio
async def test_no_direct_dispatch_or_recovery_of_unreserved_call():
    handler, call, ctx, registry, _, _, _ = case()
    decision = ToolPolicy(registry).decide(call.name, ctx, call.arguments)
    assert decision.outcome == "require_confirmation"
    with pytest.raises(MCPError):
        await mcp_writes.execute_write(registry.require(call.name), {"x": 1}, call.call_id, ctx, lambda _: ctx)
    with pytest.raises(UncertainToolInvocationError):
        await lifecycle_for(handler, ctx, registry, call.name, recovery_only=True).replay(call, ctx, decision)
    with pytest.raises(PermissionError):
        await lifecycle_for(handler, ctx, registry, call.name).begin(call, ctx, decision)


@pytest.mark.asyncio
async def test_worker_recovery_uses_only_original_order_even_after_a_lost_response(monkeypatch):
    handler, call, ctx, registry, state, op, proof = case()
    runtime = handler._actor_runtime
    runtime.task_execution_state = state
    saved = record_operation(state, op.id, owner_task_id=op.owner_task_id, status="completed", receipt_ref="mcp:"+op.id)
    store = runtime.task_operation_store = SimpleNamespace(begin=AsyncMock(), native_write_receipt=AsyncMock(return_value=proof),
        reconcile_mcp=AsyncMock(return_value=OperationWrite("reconciled", saved, saved.operations[0])))
    monkeypatch.setattr(mcp_writes, "current_spec", lambda *_: (registry.require(call.name), "unknown"))
    query = AsyncMock(return_value="completed")
    monkeypatch.setattr(mcp_writes, "_exchange", query)
    decision = ToolPolicy(registry).decide(call.name, ctx, call.arguments)
    item = await lifecycle_for(handler, ctx, registry, call.name, recovery_only=True).replay(call, ctx, decision)
    store.begin.assert_not_awaited()
    assert query.await_args.args[1] == op and not query.await_args.kwargs
    assert item.execution.replayed and item.audit["origin"]["args_hash"] == op.arguments_sha256
    assert runtime.task_execution_state == saved and runtime.replay_save_sequence == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["write", "query", "handoff", "lost_commit", "rotated", "missing_claim"])
async def test_only_last_moment_committed_claim_can_send(monkeypatch, scenario):
    from core import database
    from services.tools import mcp_grants, mcp_org, mcp_write_remote

    _, call, ctx, registry, _, op, _ = case()
    spec = registry.require(call.name)
    store = SimpleNamespace(task_id=ctx.task_id, execution_token=uuid4())
    modes, sent = [], []
    token = str(uuid4())

    def rpc(name, params):
        if name == "api_mcp_write_response":
            assert params["p_dispatch_token"] == token
            modes.append("record")
            return SimpleNamespace(execute=lambda: SimpleNamespace(data={"outcome": "recorded"}))
        assert name == "api_mcp_write_material"
        mode = params["p_mode"]
        modes.append(mode)
        if mode == "dispatch" and scenario in ("handoff", "lost_commit"):
            raise PermissionError() if scenario == "handoff" else TimeoutError()
        data = {"credential_version": 3, "envelope": {"opaque": mode == "dispatch" and scenario == "rotated"}}
        if mode != "handshake":
            data["dispatch_token"] = token
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))

    async def exchange(*, before_send, recovery, **kwargs):
        if recovery:
            assert before_send is None and modes == ["status"]
        elif scenario != "missing_claim":
            assert modes == ["handshake"]
            try:
                await before_send()
            finally:
                with pytest.raises(MCPError):
                    await before_send()
            sent.append(op.id)
        return {"operation_id": op.id, "state": "completed"}

    monkeypatch.setattr(database, "get_db", lambda: SimpleNamespace(rpc=rpc))
    monkeypatch.setattr(mcp_org, "scoped_mcp_database", lambda db, **kw: db)
    monkeypatch.setattr(mcp_grants, "write_access", lambda *_: None)
    monkeypatch.setattr(mcp_write_remote, "exchange", exchange)
    attempt = mcp_writes._exchange(store, op, spec, ctx, arguments={"x": 1},
                                  binding_digest=None if scenario == "query" else "0"*64)
    if scenario in ("write", "query"):
        assert await attempt == "completed"
        assert modes == (["status", "record"] if scenario == "query" else ["handshake", "dispatch", "record"])
    else:
        with pytest.raises((MCPError, PermissionError, TimeoutError)):
            await attempt
        assert modes == (["handshake"] if scenario == "missing_claim" else ["handshake", "dispatch"])
    assert sent == ([op.id] if scenario == "write" else [])
