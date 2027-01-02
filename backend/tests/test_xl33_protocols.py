"""Replay synthetic XL-01 traces at the desktop boundary, never a live supplier."""
import hashlib
import json
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest

from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.desktop_catalog import DESKTOP_CHATS
from services.model_gateway import ModelCallRequest, ModelGatewaySession
from tests import test_desktop_chat as chat
from tests import test_desktop_independent as db
from tests import test_desktop_kie_route as kie
from tests.rebuild_xiaolan_samples import cases
from tests.test_desktop_kie_provider import GEMINI, GEMINI_REPLY, GPT, GPT_REPLY, wire  # noqa: F401

system = chat.system
kie_system = kie.system
pool, subject, api = db.pool, db.subject, db.api


def _trace(alias):
    for frames in cases.values():
        for frame in frames:
            headers = {"Idempotency-Key": str(uuid4()), "X-Cache-Branch": frame["branch"]}
            yield headers, dict(frame["body"], model=alias)


def _send(client, headers, body):
    response = client.post(chat.PATH, json=body, headers=headers)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    chunks = chat.stream_events(response)
    assert [c for c in chunks if c.get("usage")] == [chunks[-1]]
    assert chunks[-1]["choices"] == []
    return response.headers["X-Request-Id"]


@pytest.mark.parametrize("model", DESKTOP_CHATS, ids=lambda m: m.alias)
def test_xl33_bailian(system, model):
    system.allowed = {model.model_id}
    for n, (headers, body) in enumerate(_trace(model.alias), 1):
        _send(system.client, headers, body)
        assert len(system.posted) == n == system.ledger.finish.call_count
        sent = system.posted[-1]
        assert sent["model"] == model.model_id
        assert sent["tools"] == body["tools"] and sent["tool_choice"] == "auto"
        # The request schema omits null assistant content on tool calls.
        expected = [{k: v for k, v in m.items() if v is not None} for m in body["messages"]]
        assert sent["messages"] == expected
    assert len(system.posted) == system.ledger.reserve.call_count == 33


def _response_item(message):
    if message["role"] == "tool":
        return dict(type="function_call_output", call_id=message["tool_call_id"],
                    output=message["content"])
    if message.get("tool_calls"):
        call, = message["tool_calls"]
        return dict(type="function_call", call_id=call["id"], **call["function"])
    kind = "output_text" if message["role"] == "assistant" else "input_text"
    return dict(role=message["role"], content=[dict(type=kind, text=message["content"])])


def test_xl33_terra(kie_system, wire):
    client, state = kie_system
    reply = dict(GPT_REPLY, output=[dict(type="function_call", call_id="reply", name="lookup", arguments="{}")])
    for n, (headers, body) in enumerate(_trace(GPT), 1):
        sent = wire([dict(type="response.output_text.delta", delta="ok"),
                     dict(type="response.completed", response=reply)])
        _send(client, headers, body)
        assert len(sent) == n == state["ledger"].finish.call_count
        path, payload = sent[-1]
        assert path == "/codex/v1/responses" and payload["model"] == GPT
        assert payload["input"] == [_response_item(m) for m in body["messages"]]
        assert payload["tools"] == [dict(type="function", **t["function"]) for t in body["tools"]]
        assert payload["tool_choice"] == "auto" and "previous_response_id" not in payload
    assert len(sent) == state["ledger"].reserve.call_count == 33


def test_xl33_hydrogen_rejects_tools_without_silently_rewriting_history(kie_system, wire):
    client, state = kie_system
    sent = wire([dict(choices=[dict(delta=dict(content="ok"))]),
                 dict(choices=[dict(delta={}, finish_reason="stop")]), dict(GEMINI_REPLY, choices=[])])
    for headers, body in _trace(GEMINI):
        response = client.post(chat.PATH, json=body, headers=headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "unsupported_capability"
    assert not sent
    state["ledger"].reserve.assert_not_called()
    state["ledger"].finish.assert_not_called()

    # Separate positive control. The first frame contains no tool calls or results.
    headers, body = next(_trace(GEMINI))
    del body["tools"], body["tool_choice"]
    _send(client, headers, body)
    (path, payload), = sent
    assert path == "/gemini-4-hydrogen-openai/v1/chat/completions"
    assert payload["messages"] == body["messages"]


def test_xl33_real_ledger_replay(api, subject, pool):
    ledger, actor = subject
    orders = set()
    for headers, body in _trace("xl-chat"):
        order = _send(api.client, headers, body)
        assert order not in orders
        orders.add(order)
        settled = ledger.status(actor, order)
        # Output-only fixture. Carries cross the integer boundary on call 18.
        current = len(orders) * 2_057_143
        debit = current // 1_000_000 - (current - 2_057_143) // 1_000_000
        assert settled["phase"] == "confirmed" and settled["actual"] == debit
        key_hash = hashlib.sha256(headers["Idempotency-Key"].encode()).hexdigest()
        assert ledger.lookup(actor, chat.PATH, key_hash) == dict(settled, request_id=UUID(order))
        replay = api.client.post(chat.PATH, json=body, headers=headers)
        assert replay.status_code == 409
        assert replay.json()["error"]["code"] == "request_already_completed"
        assert replay.headers["X-Request-Id"] == order
        assert ledger.status(actor, order) == settled
        assert len(api.calls) == len(orders)
    assert len(orders) == 33
    assert db.pg.balance(pool, actor) == 100 - 67


@pytest.mark.parametrize("scenario", "ABC")
@pytest.mark.parametrize("responses", [False, True])
async def test_website_flash_protocols(scenario, responses, monkeypatch):
    from tests.test_website_wire_usage import TOOLS, _mock

    monkeypatch.setattr("services.circuit_breaker.is_provider_available", lambda *_: True)
    monkeypatch.setattr("services.circuit_breaker.get_breaker", Mock())
    sent = []

    def reply(request):
        assert request.url.path.endswith("/responses" if responses else "/chat/completions")
        sent.append(json.loads(request.content))
        return _mock(request)

    model = "qwen3.8-flash"
    adapter = DashScopeChatAdapter("mock", model, session_cache_enabled=False)
    adapter._client = httpx.AsyncClient(base_url="https://invalid.example/v1", transport=httpx.MockTransport(reply))
    session = ModelGatewaySession(adapter, ModelCallRequest(
        model_id=model, usage_kind="website_chat", task_id="synthetic", org_id="tenant",
    ), event_publisher=Mock())
    try:
        for frame in cases[scenario]:
            body = frame["body"]
            historical = json.loads(json.dumps(body["messages"]))
            # Flash selects Responses only when the site also offers native web search.
            tools = body["tools"] + (TOOLS if responses else [])
            chunks = [chunk async for chunk in session.stream_chat(
                body["messages"], tools=tools, enable_builtin_tools=True, tool_choice="auto",
                max_tokens=body["max_completion_tokens"], turn_index=frame["index"],
            )]
            assert len(sent) == frame["index"] and sum(bool(c.prompt_tokens) for c in chunks) == 1
            assert body["messages"] == historical
            payload = sent[-1]
            assert payload["model"] == model and payload["stream"]
            if not responses:
                assert payload["messages"] == historical and payload["tools"] == body["tools"]
                continue
            assert any(item["type"] == "web_search" for item in payload["tools"])
            assert payload["store"] is False and "previous_response_id" not in payload
            expected = [_response_item(m) if m.get("tool_calls") or m["role"] == "tool"
                        else m for m in historical]
            assert payload["input"] == expected
            functions = [item for item in payload["tools"] if item["type"] == "function"]
            assert functions == [dict(type="function", **tool["function"]) for tool in body["tools"]]
    finally:
        await session.close()
    assert len(sent) == 11
