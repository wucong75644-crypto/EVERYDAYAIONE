"""Managed writes use the original receipt for live and restored business facts."""
from dataclasses import replace

import pytest

from services.tools import ToolCall
from services.tools.result import UncertainToolInvocationError
from services.tools.result_payload import restore_result, encode_result
from tests.test_task_execution_native_writes import case, execute
from tests.test_tool_production_integration import setup  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures('erp_write_adapter_enabled')]


@pytest.mark.parametrize('body,operation,business', [
    ({"success": True, "data": {"taskId": "job-1"}}, "accepted", "waiting"),
    ({"success": True, "data": {"id": "tag-1"}}, "completed", "success"),
    ({"success": False}, "uncertain", "unknown"),
])
async def test_dispatch_storage_and_replay_share_native_evidence(body, operation, business):
    runtime, handler, ctx, call, service, io, store, client = case(body=body)
    await execute(runtime, handler, ctx, call, service, approved=False)
    assert not runtime.task_execution_state.operations and not io.await_count
    live = await execute(runtime, handler, ctx, call, service)
    op, = runtime.task_execution_state.operations
    assert op.status == operation
    assert live.business_facts()['business_status'] == business
    stored = restore_result(store.payloads[op.id], call=call, context=ctx, decision=live.decision)
    assert stored.receipt_id == live.receipt_id
    assert stored.business_facts() == live.business_facts()
    again = ToolCall('retry-original', call.name, dict(call.arguments))
    if operation == "uncertain":
        with pytest.raises(UncertainToolInvocationError):
            await execute(runtime, handler, ctx, again, service)
    else:
        replay = await execute(runtime, handler, ctx, again, service)
        assert replay.execution.replayed and replay.chargeable_tokens == 0
        assert replay.business_facts()['business_status'] == business
        assert replay.receipt_id == live.receipt_id
    client.request_once.assert_awaited_once()
    client.request_with_retry.assert_not_awaited()


async def test_accepted_native_operation_qualifies_historical_success_without_rewriting_history():
    runtime, handler, ctx, call, service, io, store, client = case(
        body={"success": True, "data": {"taskId": "pending"}}
    )
    live = await execute(runtime, handler, ctx, call, service)
    op, = runtime.task_execution_state.operations
    historical = encode_result(replace(live, raw=replace(live.raw, metadata={})))
    store.payloads[op.id] = historical
    retry = ToolCall("old-call", call.name, dict(call.arguments))
    replay = await execute(runtime, handler, ctx, retry, service)
    assert replay.business_facts()['business_status'] == 'waiting'
    assert replay.metadata['completed'] is False
    assert replay.execution.replayed and store.payloads[op.id] is historical
    assert not historical['tool_result']['raw']['metadata']
    client.request_once.assert_awaited_once()


@pytest.mark.parametrize("foreign", [False, True])
async def test_runtime_uses_same_receipt_before_cache_and_delivery(setup, foreign):
    from types import SimpleNamespace
    from unittest.mock import Mock, AsyncMock
    from services.agent.agent_result import AgentResult
    from services.conversation_state import ConversationStopRequested
    from tests.tool_runtime_support import MockHandlerExecutor

    executor = MockHandlerExecutor(agent_domain='general')
    executor.handler.return_value = AgentResult(summary='原始查询')
    cache = Mock(get=Mock(return_value=None))
    async def complete(result):
        assert result.receipt_id
        return replace(result, raw=replace(result.raw, metadata={"coverage": "partial"}),
                       receipt_id="unrelated" if foreign else result.receipt_id)
    lifecycle = SimpleNamespace(replay=AsyncMock(return_value=None),
                                begin=AsyncMock(return_value=None), complete=complete)
    run = executor.tool_runtime.execute("social_crawler", {"query": "x"}, call_id="cached",
                                        lifecycle=lifecycle, cache=cache)
    if foreign:
        with pytest.raises(ConversationStopRequested):
            await run
        cache.put.assert_not_called()
    else:
        out = await run
        assert out.business_facts()["business_status"] == "partial"
        assert cache.put.call_args.args[-1] is out
    executor.handler.assert_awaited_once()
