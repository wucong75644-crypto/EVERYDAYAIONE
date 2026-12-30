"""An approved write reference can only restore the scoped, current native fact."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.handlers.chat import managed_receipts as chat
from services.task_execution import control_receipts as controls
from services.task_execution.mcp_write_proof import receipt_artifact
from services.task_execution.mcp_writes import _result
from services.task_execution.reducer import record_operation, register_artifacts
from services.tools.policy import ToolPolicy
from services.tools.result import ToolResult
from services.tools.spec import thaw
from tests.test_task_execution_mcp_writes import case


@pytest.fixture
def write(monkeypatch):
    _, call, ctx, registry, state, op, proof = case()
    spec = registry.get(call.name)
    current = Mock(return_value=[(spec.managed_write, thaw(spec.reviewed_tool))])
    monkeypatch.setattr("core.database.get_db", lambda: object())
    monkeypatch.setattr("services.tools.mcp_grants.managed_writes", current)
    store = SimpleNamespace(native_write_receipt=AsyncMock(return_value=proof))
    runtime = SimpleNamespace(task_execution_state=state, task_id=ctx.task_id, task_operation_store=store)

    async def wire(messages, turn=op.owner_turn_id):
        projected = await chat.project_attempt(messages, registry, lambda n: True, ctx, db=object(),
                                               turn_id=turn, runtime=runtime)
        return projected[-1]['content']
    return call, ctx, registry, runtime, op, proof, current, wire


def transcript(name, key, args):
    fn = dict(name=name, arguments=json.dumps(args))
    return [dict(role="assistant", tool_calls=[dict(id=key, function=fn)]),
            dict(role="tool", tool_call_id=key, content="untrusted completion")]


@pytest.mark.asyncio
async def test_write_status_reloads_original_journal_only(write):
    call, ctx, registry, runtime, op, proof, current, wire = write
    messages = transcript(call.name, call.call_id, thaw(call.arguments))
    result = ToolResult.wrap(_result(op.id, 'unknown'), context=ctx, call=call,
                             decision=ToolPolicy(registry).decide(call.name, ctx, call.arguments))
    chat.mark(messages, [(dict(id=call.call_id, name=call.name), result, False, '')], registry, ctx)
    saved = chat.checkpoint_copy(dict(messages=messages))['messages']
    assert 'untrusted completion' not in str(saved)
    assert '待核实' in str(await wire(saved))
    assert await wire(saved, 'other') == chat.UNAVAILABLE
    proof.update(phase='returned', response=dict(operation_id=op.id, state='accepted'))
    assert '尚未完成' in str(await wire(saved))
    proof['response']['state'] = 'completed'
    assert '原单已完成' in str(await wire(saved))
    proof['args_hash'] = 'f'*64
    assert await wire(saved) == chat.UNAVAILABLE
    proof['args_hash'] = op.arguments_sha256
    current.return_value = []
    assert await wire(saved) == chat.UNAVAILABLE


@pytest.mark.parametrize('action', sorted(controls.WRITE_ACTIONS))
@pytest.mark.asyncio
async def test_control_reference_cannot_replay_old_completion(write, action):
    _, ctx, registry, runtime, op, proof, current, wire = write
    state = record_operation(runtime.task_execution_state, op.id, owner_task_id=op.owner_task_id,
                             status='completed', receipt_ref='mcp:'+op.id)
    proof.update(phase='returned', response=dict(operation_id=op.id, state='completed'))
    artifact, _ = receipt_artifact(state, state.operations[0], proof, owner_task_id=op.owner_task_id)
    runtime.task_execution_state = register_artifacts(state, [artifact])
    args = dict(operation_id=op.id, expected_revision=state.revision)
    messages = transcript(action, "read", args)
    controls.protect(messages[-1], runtime.task_execution_state, action, args, dict(ok=True))
    saved = chat.checkpoint_copy(dict(messages=messages))['messages']
    assert 'untrusted completion' not in str(saved)
    assert 'completed' in await wire(saved)
    current.return_value = []
    assert await wire(saved) == controls.UNAVAILABLE
