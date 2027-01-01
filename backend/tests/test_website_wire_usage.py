"""Website provider calls use a fake transport, including the streamed tool loop."""
import asyncio
import copy
import json
from unittest.mock import Mock

import httpx
import pytest

from services import model_cache_usage
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.agent.observability import website_wire
from services.model_gateway import ModelCallRequest, ModelGatewaySession

MODEL = "qwen3.8-flash"
TOOLS = [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}]


def _mock(request):
    if request.url.path.endswith("/responses"):
        assert request.headers["x-dashscope-session-cache"] == "disable"
        assert json.loads(request.content)["store"] is False
        assert "previous_response_id" not in json.loads(request.content)
        events = [{"type": "response.output_text.delta", "delta": "ok"},
                  {"type": "response.completed", "response": {"usage": {"input_tokens": 3000,
                    "output_tokens": 2, "input_tokens_details": {"cached_tokens": 2500}}}}]
    else:
        events = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"prompt_tokens": 3000, "completion_tokens": 2,
                   "prompt_tokens_details": {"cached_tokens": 2500}}}]
    return httpx.Response(200, text="".join("data: "+json.dumps(e)+"\n\n" for e in events)+"data: [DONE]\n\n")


@pytest.mark.parametrize("responses", [False, True])
async def test_twenty_rounds_new_consumer_task_each_frame(monkeypatch, responses):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    monkeypatch.setattr("services.agent.observability.chat_stream.publish_chat_stream_summary", lambda _: None)
    monkeypatch.setattr("services.circuit_breaker.is_provider_available", lambda *_: True)
    monkeypatch.setattr("services.circuit_breaker.get_breaker", Mock())
    transport = Mock(side_effect=_mock)
    adapter = DashScopeChatAdapter("api-secret", MODEL, session_cache_enabled=False)
    adapter._client = httpx.AsyncClient(base_url="https://invalid.example/v1", transport=httpx.MockTransport(transport))
    # Historical aliases may survive in the gateway even after adapter canonicalization.
    alias = "qwen3.5-plus" if responses else MODEL
    session = ModelGatewaySession(adapter, ModelCallRequest(model_id=alias, usage_kind="website_chat",
        task_id="private-task", org_id="private-org"), event_publisher=Mock())
    messages = [{"role": "system", "content": "policy"},
                {"role": "system", "content": "<context>private-memory</context>"},
                {"role": "system", "content": "<turn><current_time>11:59</current_time></turn>"},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.org/?private-link"}}]}]
    try:
        for i in range(20):
            if i == 8:
                messages[2]["content"] = "<turn><current_time>12:00</current_time></turn>"
            if i == 10:
                messages[1]["content"] = "<context>new-permission</context>"
            if i == 12:
                messages[3]["content"][0]["image_url"]["url"] = "https://example.org/?new-link"
            messages += [{"role": "assistant", "tool_calls": [{"id": f"abc-{i}", "type": "function",
                            "function": {"name": "probe", "arguments": "{}"}}]},
                         {"role": "tool", "tool_call_id": f"abc-{i}", "content": "private-tool"}]
            before = copy.deepcopy(messages)
            tools = TOOLS if i < 15 else TOOLS + [{"type": "function", "function": {"name": "probe"}}]
            stream = session.stream_chat(messages, tools=tools, enable_builtin_tools=responses, turn_index=i + 1)
            chunks = []
            # An async-generator continuation need not inherit the first frame's ContextVar.
            while True:
                try:
                    chunks.append(await asyncio.create_task(anext(stream)))
                except StopAsyncIteration:
                    break
            assert messages == before and sum(c.prompt_tokens for c in chunks) == 3000
            body = json.loads(transport.call_args.args[0].content)
            items = body["input" if responses else "messages"]
            assert "private-tool" in json.dumps(items) and len(items) == len(messages)
            row = json.loads(log.info.call_args.args[1])
            assert row["task_kind"] == "website_chat" and row["cached_tokens"] == 2500
            wire = row["website_wire"]
            assert wire["request_index"] == i and wire["turn_index"] == i + 1 and wire["attempt"] == 1
            assert wire["first_media_index"] == 3 and wire["messages"] == len(messages)
            assert wire["first_change"] == {0: "initial", 8: "time", 10: "session",
                                             12: "media", 15: "tools"}.get(i, "append")
            assert wire["stable_messages"] == {0: 0, 8: 2, 10: 1, 12: 3}.get(i, len(messages)-2)
        assert log.info.call_count == transport.call_count == 20
        assert len({json.loads(call.args[1])["website_wire"]["trace"]
                    for call in log.info.call_args_list}) == 1
        assert "private-" not in str(log.info.call_args_list) and "api-secret" not in str(log.info.call_args_list)
    finally:
        await session.close()
    assert not session._website_wire and website_wire.current.get() is None


def test_comparison_is_bounded_and_never_shortens_history():
    messages = [{"role": "user", "content": "x"}] * 1000
    trace = {}
    token = website_wire.current.set(trace)
    try:
        for protocol in ["dashscope.responses", "dashscope.responses", "dashscope.chat_completions"]:
            assert len(website_wire.measure(messages, {}, protocol)) == 1000
            if "previous" in trace:
                expected = "limit" if protocol.endswith("responses") else "model_or_protocol"
                assert trace["summary"]["first_change"] == expected
            website_wire.accepted()
        assert len(trace["previous"][2]) == 512
    finally:
        website_wire.current.reset(token)


async def test_parallel_identical_sessions_have_unrelated_random_traces(monkeypatch):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    monkeypatch.setattr("services.agent.observability.chat_stream.publish_chat_stream_summary", lambda _: None)
    monkeypatch.setattr("services.circuit_breaker.is_provider_available", lambda *_: True)
    monkeypatch.setattr("services.circuit_breaker.get_breaker", Mock())

    async def chat():
        adapter = DashScopeChatAdapter("fake", MODEL, session_cache_enabled=False)
        adapter._client = httpx.AsyncClient(base_url="https://invalid.example/v1", transport=httpx.MockTransport(_mock))
        session = ModelGatewaySession(adapter, ModelCallRequest(model_id=MODEL, usage_kind="website_chat",
            task_id="same", request_id="same", trace_id="same"), event_publisher=Mock())
        try:
            for _ in range(2):
                async for _ in session.stream_chat([{"role": "user", "content": "same"}]):
                    pass
        finally:
            await session.close()

    await asyncio.gather(chat(), chat())
    traces = {}
    for call in log.info.call_args_list:
        wire = json.loads(call.args[1])["website_wire"]
        assert len(bytes.fromhex(wire["trace"])) == 16
        traces.setdefault(wire["trace"], []).append(wire["first_change"])
    assert list(traces.values()) == [["initial", "unchanged"], ["initial", "unchanged"]]
