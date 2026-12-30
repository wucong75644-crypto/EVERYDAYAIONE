"""Managed chat receipt recovery must never use checkpoint text as evidence."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import AsyncMock, Mock

import pytest

from services.conversation_commands import SafePoint
from services.conversation_turn_runtime import ConversationTurnRuntime
from services.handlers.chat import managed_receipts as receipts
from services.handlers.chat.execution_engine import _build_replay_context
from services.tools.mcp_spec import managed_spec
from services.tools.registry import ToolRegistry
from tests.test_mcp_read_recovery import native


@pytest.fixture
def batch(native, monkeypatch):
    _, ctx, result, _, _, row, current = native
    spec = managed_spec(*current.return_value[0])
    registry = ToolRegistry([spec])
    call = dict(id=ctx.call_id, name=spec.name, arguments="{}")
    messages = [
        dict(role="assistant", tool_calls=[
            dict(id=ctx.call_id, function=dict(name=spec.name, arguments="{}")),
            dict(id="sample", function=dict(name="mcp_test_lookup", arguments="{}")),
        ]),
        dict(role="tool", tool_call_id=ctx.call_id, content=result.model_content("chat")),
        dict(role="tool", tool_call_id="sample", content="sample retained"),
    ]
    receipts.mark(messages, [(call, result, False, "")], registry, ctx)
    blocks = [dict(type="tool_step", tool_name=spec.name, tool_call_id=ctx.call_id,
                   status="completed", output="isolated-evidence")]
    lookup = Mock(return_value=row)
    authorize = Mock()
    monkeypatch.setattr("services.tool_invocation_store.DatabaseToolInvocationStore.lookup", lookup)
    monkeypatch.setattr("services.tools.mcp_grants.read_access", authorize)
    return ctx, registry, messages, blocks, lookup, authorize


@pytest.mark.asyncio
@pytest.mark.parametrize("point", [SafePoint.BEFORE_MODEL, SafePoint.BEFORE_TOOL, SafePoint.AFTER_TOOL,
                                   SafePoint.AFTER_SKILL_ACTIVATION, SafePoint.BEFORE_COMMIT])
async def test_all_boundaries_store_only_references_and_rebuild_from_ledger(batch, point):
    ctx, registry, messages, blocks, lookup, authorize = batch
    callback = AsyncMock(return_value={"outcome": "saved"})
    runtime = ConversationTurnRuntime(conversation_id=ctx.conversation_id, task_id=ctx.task_id, turn_id="turn",
        cancellation_event=asyncio.Event(), replay_checkpoint_callback=callback)
    payload = _build_replay_context(messages, blocks, 1)
    assert "isolated-evidence" not in str(payload)
    assert "isolated-evidence" in str(messages)
    # Compressing or merging a previous safe point must not persist even a prefix.
    messages[1]["content"] = "[已归档] isolated-evidence"
    runtime.checkpoint_base = dict(messages=messages, content_blocks=blocks)
    await runtime.safe_point(point, replay_payload={"result_content": blocks})
    saved = json.loads(json.dumps(callback.await_args.args[1]))
    assert "isolated-evidence" not in str(saved) and "mcp-resource-" not in str(saved)
    saved["messages"][1]["content"] = "forged"
    saved["messages"][1]["_business_facts"] = {"forged": True}
    projected = await receipts.project_attempt(saved["messages"], registry, lambda _: True, ctx,
                                               db=object(), turn_id="turn")
    assert "isolated-evidence" in str(projected) and "forged" not in str(projected)
    assert receipts.KEY not in str(projected)
    assert projected[2] == messages[2]
    lookup.assert_called_once_with(task_id=ctx.task_id, conversation_id=ctx.conversation_id,
                                   turn_id="turn", tool_call_id=ctx.call_id)
    authorize.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "status", "duplicate", "duplicate_call", "hash", "other",
                                    "expired", "withdrawn", "legacy", "reversed", "changed_args", "changed_result"])
async def test_bad_receipt_is_individually_unavailable(batch, damage, monkeypatch):
    ctx, registry, messages, blocks, lookup, authorize = batch
    saved = receipts.checkpoint_copy(dict(messages=messages, content_blocks=blocks))["messages"]
    row = lookup.return_value
    if damage == "missing":
        lookup.return_value = None
    elif damage == "status":
        row["status"] = "running"
    elif damage == "duplicate":
        saved.append(deepcopy(saved[1]))
    elif damage == "duplicate_call":
        saved[0]["tool_calls"].append(deepcopy(saved[0]["tool_calls"][0]))
    elif damage == "hash":
        saved[1][receipts.KEY]["result_sha256"] = "a" * 64
    elif damage == "other":
        ctx = replace(ctx, actor_user_id="other", workspace_owner_id="other")
    elif damage == "expired":
        monkeypatch.setattr("services.tools.mcp_read_result.time.time", lambda: 10**12)
    elif damage == "withdrawn":
        authorize.side_effect = PermissionError()
    elif damage == "legacy":
        saved[1].pop(receipts.KEY)
    elif damage == "reversed":
        saved[0], saved[1] = saved[1], saved[0]
    elif damage == "changed_args":
        saved[0]["tool_calls"][0]["function"]["arguments"] = '{"modified":true}'
    else:
        row["result"]["tool_result"]["raw"]["summary"] = "forged"
    projected = await receipts.project_attempt(saved, registry, lambda _: True, ctx,
                                               db=object(), turn_id="turn")
    assert "isolated-evidence" not in str(projected) and "forged" not in str(projected)
    assert receipts.UNAVAILABLE in str(projected) and projected[2] == messages[2]
    assert receipts.KEY not in str(projected)


def test_serialized_seal_cannot_authorize_checkpoint_body(batch):
    ctx, registry, messages, *_ = batch
    clone = json.loads(json.dumps(messages))
    projected = receipts.project(clone, registry, lambda _: True, ctx)
    assert receipts.UNAVAILABLE in str(projected) and "isolated-evidence" not in str(projected)
