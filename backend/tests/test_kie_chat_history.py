"""Compare KIE Chat history with the actual outbound JSON, without provider access."""
from copy import deepcopy
import json

import pytest

from services.adapters.kie.chat_adapter import KieChatAdapter
from services.adapters.kie.client import KieClient
from tests.test_attempt_tools import client


@pytest.mark.parametrize("model", ["gemini-3-pro", "gemini-3-flash", "gemini-3.8-flash"])
@pytest.mark.parametrize("stream", [True, False])
async def test_historical_calls_do_not_grant_tools(model, stream):
    adapter = KieChatAdapter(KieClient("test"), model)
    wire = []
    adapter.client._client = client(wire, {"id": "a", "created": 1,
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}, sync=not stream)
    private = "private-sentinel"
    url = "https://example.org/image.png"
    calls = [{"id": key, "type": "function",
              "function": {"name": "lookup", "arguments": '{ "id": "' + key + '" }'}}
             for key in ("a", "b")]
    dirty = deepcopy(calls)
    for call in dirty:
        call.update(index=42, timestamp=private)
        call["function"]["extra"] = private
    structured = [{"type": "text", "text": "not_started"}, {"type": "image_url", "image_url": {"url": url}}]
    supported = model != "gemini-3.8-flash"
    try:
        for first, second in (("b", "a"), ("a", "b")):
            history = [
                {"role": "user", "content": "question", "tool_call_id": private, "tool_calls": dirty},
                {"role": "assistant", "content": None, "tool_calls": dirty, "tool_call_id": private,
                 "_dashscope_output": private, "reasoning_content": private},
                {"role": "tool", "content": structured, "tool_call_id": first, "_business_facts": private},
                {"role": "tool", "content": "ok", "tool_call_id": second, "tool_calls": dirty,
                 "attachments": [{"type": "image", "url": url, "timestamp": private}]},
                {"role": "assistant", "content": "done", "tool_calls": []},
            ]
            original = deepcopy(history)
            expected = [
                {"role": "user", "content": "question"},
                {"role": "assistant", "content": ""},
                {"role": "tool", "content": deepcopy(structured)},
                {"role": "tool", "content": [{"type": "text", "text": "ok"}, structured[1]]},
                {"role": "assistant", "content": "done"},
            ]
            if supported:
                expected[1]["tool_calls"] = calls
                expected[2]["tool_call_id"] = first
                expected[3]["tool_call_id"] = second
            formatted = adapter.format_messages_from_history(history)
            assert [m.model_dump(mode="json", exclude_none=True) for m in formatted] == expected
            if stream:
                _ = [chunk async for chunk in adapter.stream_chat(history, tools=[])]
            else:
                await adapter.chat_sync(history, tools=[])
            assert wire[-1]["messages"] == expected
            assert not wire[-1].get("tools") and private not in json.dumps(wire[-1])
            assert history == original
        assert len(wire) == 2
        assert (wire[0]["messages"] != wire[1]["messages"]) is supported
    finally:
        await adapter.close()


async def test_retry_to_kie_keeps_completed_history_without_reopening_tools():
    from tests.test_attempt_tools import dash
    from tests.test_model_gateway_retry import setup

    wire = []
    adapter = KieChatAdapter(KieClient("test"), "gemini-3-pro")
    adapter.client._client = client(wire, {"id": "a", "created": 1,
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
    history = [
        {"role": "user", "content": "lookup"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "past", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "past", "content": "done"},
    ]
    session, *_ = setup(dash(wire, status=503), adapter, models=("qwen3.8-flash", "gemini-3-pro"))
    try:
        chunks = [chunk async for chunk in session.stream_chat(messages=deepcopy(history), tools=[])]
        failed, success = session.last_result.attempts
        assert failed.context.attempt_id != success.context.attempt_id == chunks[-1].attempt_context.attempt_id
        assert len(wire) == 2 and all(not request.get("tools") for request in wire)
        assert wire[1]["messages"] == history
        assert not any(chunk.tool_calls for chunk in chunks)
        assert "".join(chunk.content or "" for chunk in chunks) == "ok"
    finally:
        await session.close()
