"""Actual post-lease gateway checks for scheduled model requests."""
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.agent.scheduled_task_agent import ScheduledTaskAgent
from services.agent.stop_policy import synthesize_wrap_up
from services.model_gateway import ModelCallRequest, ModelGateway, ModelRetryPolicy
from services.scheduler.managed_stream import ManagedStream, ScheduledAccessLost
from services.tools import mcp_grants
from services.tools.mcp_read_result import normalize_read_result
from services.tools.result import ToolResult
from tests.test_mcp_spec import CTX, GOOD, build
from tests.test_model_gateway import _chunk
from tests.test_scheduled_task_agent import make_task


def setup_gateway(guard, events, *, retry=None):
    async def stream_chat(**kwargs):
        events.append("provider")
        yield _chunk("ok")

    adapter = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    gateway = ModelGateway(adapter_factory=Mock(return_value=adapter))
    return gateway.open_chat(ModelCallRequest(model_id="synthetic", prepare_stream=guard.prepare_stream,
                                               retry_policy=retry))


async def test_revocation_after_wait_stops_wrap_up_and_stays_latched(monkeypatch):
    spec, events = build(), []
    guard = ManagedStream(object(), CTX, [spec])
    session = setup_gateway(guard, events)
    access = Mock()
    monkeypatch.setattr(mcp_grants, "read_access", access)
    try:
        assert [c.content async for c in session.stream_chat(messages=[], tools=[spec.to_schema()])] == ["ok"]
        original = session._acquire_slot

        async def acquire(*args):
            lease = await original(*args)
            access.side_effect = PermissionError()
            return lease

        monkeypatch.setattr(session, "_acquire_slot", acquire)
        assert await synthesize_wrap_up(session, [{"role": "user", "content": "prior"}]) is None
        access.side_effect = None
        with pytest.raises(ScheduledAccessLost):
            await guard.check()
        assert events == ["provider"] and access.call_count == 2
    finally:
        await session.close()


async def test_expired_resource_after_compaction_blocks_send(monkeypatch):
    spec, events = build(), []
    context = replace(CTX, call_id="call", task_id="task")
    guard = ManagedStream(object(), context, [spec])
    expiry = time.time() + 123
    raw = normalize_read_result({"content": [{"type": "resource_link", "uri": "urn:doc:123",
                                               "expiresAt": expiry}]}, spec=spec, context=context,
                                arguments=GOOD, redact_values=())
    result = ToolResult(raw, "agent", raw.status, None, None, {})
    await guard.on_tool_end(None, spec.name, GOOD, result, "success", 1, False, False, "call")
    assert guard.expiry == expiry
    session = setup_gateway(guard, events)
    monkeypatch.setattr("services.scheduler.managed_stream.time", SimpleNamespace(time=lambda: expiry))
    try:
        with pytest.raises(ScheduledAccessLost):
            _ = [c async for c in session.stream_chat(messages=[], tools=None)]
        assert guard.stopped and not events
    finally:
        await session.close()


async def test_retry_projection_then_host_authorization(monkeypatch):
    spec, events = build(), []
    guard = ManagedStream(object(), CTX, [spec])
    policy = ModelRetryPolicy(Mock(), AsyncMock(), Mock(),
                              prepare_stream=lambda _, data: events.append("retry") or data)
    session = setup_gateway(guard, events, retry=policy)
    monkeypatch.setattr(mcp_grants, "read_access", lambda _, binding: events.append(binding))
    try:
        _ = [c async for c in session.stream_chat(messages=[])]
        assert events == ["retry", spec.managed_read, "provider"]
    finally:
        await session.close()


def test_last_summary_not_carried_into_managed_run():
    task = make_task(last_summary="old private data")
    task["execution_policy"] = {"managed_capabilities": {"name": "version"}}
    assert "old private data" not in str(ScheduledTaskAgent(Mock(), task)._build_light_context())
