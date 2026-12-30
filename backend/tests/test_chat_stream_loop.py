"""The compatibility Web path must never enter the private model loop directly."""

import asyncio
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from schemas.message import TextPart
from services.handlers.chat import stream_runner


def test_no_direct_compatibility_loop():
    assert find_spec("services.handlers.chat.stream_loop") is None


@pytest.mark.asyncio
async def test_cancel_before_provider_preserves_anchor_once(monkeypatch):
    handler = SimpleNamespace(
        org_id="org-1", _adapter=None, _pending_emit_payloads=[],
        _save_accumulated_content=AsyncMock(), _save_accumulated_blocks=AsyncMock(),
        _handle_user_cancel=AsyncMock(), on_complete=AsyncMock(),
    )
    websocket = MagicMock()
    websocket.is_cancelled.return_value = True
    websocket.check_steer.return_value = "补充"
    request = stream_runner.LegacyStreamRequest(
        task_id="task", message_id="message", conversation_id="conversation",
        user_id="user", content=[TextPart(text="问题")], model_id="model",
    )

    async def cancelled(*, request, cancellation_event, **kwargs):
        await asyncio.wait_for(cancellation_event.wait(), timeout=1)
        assert request.steer_reader() == "补充"
        for location in ("loop_top", "cleanup"):
            await request.on_cancel([], [], "partial", "", location)
        raise asyncio.CancelledError

    monkeypatch.setattr(stream_runner, "execute_chat", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await stream_runner.run_legacy_chat_stream(
            handler=handler, request=request, websocket=websocket,
        )
    handler._handle_user_cancel.assert_awaited_once_with(
        "task", "message", "conversation", [], [], "loop_top",
        partial_text="partial", partial_thinking="",
    )
    handler.on_complete.assert_not_awaited()
