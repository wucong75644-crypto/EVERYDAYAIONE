"""Compare consumed attempts against independent HTTP request bytes."""
import asyncio
import json

import httpx
import pytest

from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.model_gateway import _collect_stream_response
from services.model_tool_offer import consumed_functions
from tests.test_dashscope_responses import FUNCTION, SEARCH, terminal
from tests.test_model_gateway_retry import setup
from tests.test_chat_gateway_retry_integration import environment

MESSAGES = [{"role": "user", "content": "hi"}]


def dash(wire, model="qwen3.8-max", status=200):
    def handle(request):
        wire.append(json.loads(request.content))
        event = terminal() if request.url.path.endswith("responses") else {
            "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(status, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")

    adapter = DashScopeChatAdapter(api_key="test", model=model)
    adapter._client = httpx.AsyncClient(base_url="https://example.com/v1", transport=httpx.MockTransport(handle))
    return adapter


@pytest.mark.asyncio
async def test_consumed_attempt():
    wire = []
    session, *_ = setup(dash(wire), models=("qwen3.8-max", "qwen3.8-flash"))
    try:
        chunks = [c async for c in session.stream_chat(
            messages=MESSAGES, tools=[FUNCTION, SEARCH], enable_builtin_tools=True)]
        assert chunks[0].attempt_context.tool_offer.tools == wire[0]["tools"]
    finally:
        await session.close()


@pytest.mark.parametrize("choice", ["none", {"type": "function", "function": {"name": "lookup"}}])
@pytest.mark.parametrize("native", [True, False])
async def test_choice_and_diagnostic_limit(choice, native):
    from services.agent.observability.model_request import capture_requests, MAX_SCHEMA_BYTES

    wire, rows = [], []
    session, *_ = setup(dash(wire), models=("qwen3.8-flash", "deepseek-v4-pro"))
    large = {"type": "function", "function": {**FUNCTION["function"], "description": "x" * (MAX_SCHEMA_BYTES + 1)}}
    try:
        with capture_requests(rows):
            result = await _collect_stream_response(session, messages=MESSAGES,
                tools=[large, SEARCH], enable_builtin_tools=native, tool_choice=choice)
        offer = result.attempt_context.tool_offer
        large["function"].clear()
        assert rows[0]["tools_schema"] is None
        assert offer.tools == wire[0]["tools"]
        assert offer.tool_choice == wire[0]["tool_choice"]
        assert set(consumed_functions(result.attempt_context).functions) == (
            set() if choice == 'none' else {'lookup'})
        assert bool(offer.hosted) == native
        assert ("web_search" in [f["name"] for f in offer.functions]) != native
        empty = await _collect_stream_response(session, messages=MESSAGES, tools=[])
        assert not empty.attempt_context.tool_offer.tools and "tools" not in wire[1]
        assert empty.attempt_context.attempt_id != result.attempt_context.attempt_id
    finally:
        await session.close()


def client(wire, event, *, sync=False):
    def handle(request):
        wire.append(json.loads(request.content))
        if sync:
            return httpx.Response(200, json=event)
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
    return httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle))


async def test_kie_hosted_origin_and_same_named_function():
    from services.adapters.kie.chat_adapter import KieChatAdapter
    from services.adapters.kie.client import KieClient

    wire = []
    adapter = KieChatAdapter(KieClient("test"), "gemini-3-pro")
    hosted = adapter.create_google_search_tool()
    adapter.client._client = client(wire, {"id": "a", "created": 1, "credits_consumed": 1.25,
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
    session, *_ = setup(adapter)
    try:
        for tool in [hosted, hosted.model_dump(exclude_none=True)]:
            result = await _collect_stream_response(session, messages=MESSAGES, tools=[tool])
            offer = result.attempt_context.tool_offer
            assert offer.tools == wire[-1]["tools"]
            assert bool(offer.hosted) == (tool is hosted)
            assert bool(offer.functions) != bool(offer.hosted)
        assert len(wire) == 2
        local = adapter.create_function_tool('googleSearch', 'local only', {'type': 'object'})
        result = await _collect_stream_response(session, messages=MESSAGES, tools=[hosted, local])
        selected = consumed_functions(result.attempt_context)
        assert selected.functions == {'googleSearch': wire[-1]['tools'][1]['function']}
        assert not selected.hosted
    finally:
        await session.close()


async def test_google_native_config():
    from unittest.mock import Mock
    from services.adapters.google.chat_adapter import GoogleChatAdapter

    adapter = GoogleChatAdapter("gemini-2.5-flash", "test")
    sdk = adapter.client._client = Mock()
    sdk.models.generate_content_stream.return_value = [Mock(text="ok", usage_metadata=None, candidates=[])]
    session, *_ = setup(adapter, models=(adapter.model_id, "qwen3.8-flash"))
    try:
        result = await _collect_stream_response(session, messages=MESSAGES, tools=[FUNCTION])
        assert sdk.models.generate_content_stream.call_args.kwargs["config"].tools is None
        assert result.attempt_context.tool_offer.tools == []
        direct = await adapter.chat_sync(messages=MESSAGES, tools=[FUNCTION])
        assert direct.tool_offer.evidence == "sdk_response" and not direct.tool_offer.tools
        sdk.models.generate_content_stream.side_effect = ValueError("local SDK validation")
        from services.model_gateway import ModelGatewayError
        with pytest.raises(ModelGatewayError):
            await _collect_stream_response(session, messages=MESSAGES, tools=[FUNCTION])
        assert session.last_result.attempts[0].context.tool_offer is None
        assert not session.last_result.attempts[0].partial_output
        assert session.last_result.partial_output  # earlier round still prevents replay
    finally:
        await session.close()


@pytest.mark.parametrize("router", [True, False])
async def test_direct_non_stream(router):
    from services.adapters.openrouter.chat_adapter import OpenRouterChatAdapter

    wire = []
    adapter = OpenRouterChatAdapter("test", "anthropic/claude-sonnet-4") if router else DashScopeChatAdapter("test", "qwen3.8-flash")
    adapter._client = client(wire, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}, sync=True)
    try:
        result = await adapter.chat_sync(messages=MESSAGES, tools=[FUNCTION], tool_choice="none")
        assert result.tool_offer.tools == wire[0].get("tools", [])
        assert result.tool_offer.tool_choice == wire[0].get("tool_choice")
    finally:
        await adapter.close()


async def test_parallel_fallback_consumes_only_router_attempt(record_property):
    from services.adapters.openrouter.chat_adapter import OpenRouterChatAdapter

    async def run(tag):
        wire = []
        model = "anthropic/claude-sonnet-4"
        router = OpenRouterChatAdapter("test", model)
        router._client = client(wire, {"choices": [{"delta": {"content": tag}, "finish_reason": "stop"}]})
        session, _, factory, _ = setup(dash(wire, status=503), router, models=("qwen3.8-flash", model))
        try:
            result = await _collect_stream_response(session, messages=MESSAGES, enable_builtin_tools=True,
                tools=[SEARCH, {"type": "function", "function": {**FUNCTION["function"], "description": tag}}])
            failed, success = session.last_result.attempts
            assert factory.call_count == len(wire) == 2
            assert failed.context.tool_offer.tools == wire[0]["tools"]
            assert result.attempt_context.tool_offer.tools == wire[1]["tools"]
            assert result.attempt_context.attempt_id == success.context.attempt_id != failed.context.attempt_id
            assert failed.context.request_id == result.attempt_context.request_id
            assert result.content == tag and result.attempt_context.tool_offer.functions[1]["description"] == tag
            selected = consumed_functions(result.attempt_context)
            assert selected.functions['lookup']['description'] == tag
            assert 'web_search' in selected.functions and not selected.hosted
            record_property(tag, json.dumps({
                "request": result.attempt_context.request_id,
                "attempts": [(a.context.attempt_id, a.context.tool_offer.protocol, a.status, a.usage)
                             for a in (failed, success)],
                "consumed": result.attempt_context.attempt_id,
            }))
            return result.attempt_context.attempt_id
        finally:
            await session.close()

    assert len(set(await asyncio.gather(run("left"), run("right")))) == 2


async def test_strict_host_consumes_empty_offer():
    from services.handlers.chat.execution_engine import _read_turn
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_prompt_items_delivery import prompt_case

    runtime, prepared, _, request = await prompt_case(ordinary_reply=True)
    prepared.reply_content_available = True
    prepared.stream_kwargs = {}
    runtime.wait_for_command = asyncio.Event().wait
    wire = []
    adapter = DashScopeChatAdapter("test", "qwen3.8-flash")
    draft = {"shared_blocks": [], "items": [{"blocks": [{"markdown": text, "purpose": "input"}]} for text in ("一", "二")]}
    adapter._client = client(wire, {"choices": [{"delta": {"content": json.dumps(draft)}, "finish_reason": "stop"}]})
    session, *_ = setup(adapter, models=(adapter.model_id, "deepseek-v4-pro"))
    prepared.model_gateway = session
    tools = [{"type": "function", "function": {**FUNCTION["function"], "name": f"probe_{i}"}} for i in range(12)]
    try:
        await _read_turn(prepared, tools, asyncio.Event(), CollectingExecutionSink(), StreamTotals(), [], runtime, request=request)
        assert prepared.model_visible_tools == {}
        assert len(tools) == 12
        assert len(wire) == 1 and "tools" not in wire[0] and "response_format" in wire[0]
        assert prepared.consumed_attempt.tool_offer.tools == []
        assert prepared.consumed_attempt.attempt_id == session.last_attempt_context.attempt_id
    finally:
        await session.close()


async def test_tool_loop_reads_per_round_and_nested_edits_are_isolated():
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor

    wire = []
    session, *_ = setup(dash(wire), models=("qwen3.8-flash", "deepseek-v4-pro"))
    loop = ToolLoopExecutor(session, None, [], LoopConfig(3, 10000, 5), LoopStrategy())
    try:
        for count in (14, 5, 23):
            tools = [{"type": "function", "function": {**FUNCTION["function"], "name": f"probe_{i}"}} for i in range(count)]
            calls, *_ = await loop._stream_one_turn(MESSAGES, tools)
            assert not calls and not loop._builtin_executed
            assert loop.consumed_attempt.tool_offer.tools == wire[-1]["tools"]
            assert loop.consumed_attempt.attempt_id == session.last_result.attempts[0].context.attempt_id
        assert len(wire) == 3
        choice = {"type": "function", "function": {"name": "lookup"}}
        async for chunk in session.stream_chat(messages=MESSAGES, tools=[FUNCTION], tool_choice=choice):
            offer = chunk.attempt_context.tool_offer
            offer.functions[0]["parameters"]["properties"]["id"]["type"] = "edited"
            offer.tool_choice["function"]["name"] = "edited"
        saved = session.last_result.attempts[0].context.tool_offer
        assert saved.tools == wire[-1]["tools"] and saved.tool_choice == wire[-1]["tool_choice"]
    finally:
        await session.close()


@pytest.mark.parametrize("case", ["before", "encode", "disconnect", "empty", "partial", "idle", "complete"])
async def test_transport_and_consumption_boundaries(case, record_property):
    from unittest.mock import AsyncMock
    from services.agent.execution_budget import ExecutionBudget
    from services.model_gateway import ModelCallRequest, ModelGatewaySession, ModelGatewayTimeoutError
    from services.adapters.dashscope.chat_adapter import DashScopeStreamProtocolError

    wire, seen = [], []

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            if case != "empty":
                yield b'data: {"choices":[]}\n\n'
                if case == "idle":
                    await asyncio.Event().wait()
                yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                if case == "partial":
                    return
                yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"lookup","arguments":"{}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
            yield b'data: [DONE]\n\n'

    def handle(request):
        wire.append(json.loads(request.content))
        if case == "disconnect":
            raise httpx.ReadError("lost", request=request)
        return httpx.Response(200, stream=Events())

    adapter = DashScopeChatAdapter("test", "deepseek-v4-pro")
    adapter._client = httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle))
    if case == "before":
        adapter._get_client = AsyncMock(side_effect=RuntimeError("before transport"))
    session = ModelGatewaySession(adapter, ModelCallRequest(
        model_id=adapter.model_id, budget=ExecutionBudget(max_wall_time=5), idle_timeout=0.1))
    tools = [FUNCTION] if case != "encode" else [{"type": "function", "function": {"description": float("nan")}}]
    try:
        async def consume():
            async for chunk in session.stream_chat(messages=MESSAGES, tools=tools):
                seen.append(chunk)

        if case in {"complete", "empty"}:
            await consume()
        else:
            from services.adapters.dashscope.chat_adapter import DashScopeAPIError
            expected = {"before": RuntimeError, "idle": ModelGatewayTimeoutError,
                        "partial": DashScopeStreamProtocolError}.get(case, DashScopeAPIError)
            with pytest.raises(expected):
                await consume()
        result = session.last_result
        attempt, = result.attempts
        record_property("attempt", json.dumps({
            "request": result.request_id, "attempt": attempt.context.attempt_id, "http_requests": len(wire),
            "events": ["body" if c.content else "tool_delta" if c.tool_calls else "empty" for c in seen],
            "status": result.status, "error": result.error_code, "partial": result.partial_output,
            "usage": result.usage, "finish": [c.finish_reason for c in seen if c.finish_reason],
        }))
        assert attempt.partial_output == bool(seen)
        assert len(wire) == int(case not in {"before", "encode"})
        if wire:
            assert attempt.context.tool_offer.tools == wire[0]["tools"]
            assert attempt.context.tool_offer.evidence == ("transport_error" if case == "disconnect" else "http_response")
        else:
            assert attempt.context.tool_offer is None
        assert len(seen) == {"partial": 2, "idle": 1, "complete": 4}.get(case, 0)
        assert result.partial_output == (case in {"partial", "idle"})
        assert all(c.attempt_context.attempt_id == attempt.context.attempt_id for c in seen)
        assert all(c.attempt_context.request_id == result.request_id for c in seen)
        if seen:
            assert not seen[0].content and not seen[0].tool_calls
        if len(seen) > 1:
            assert seen[1].content == "ok"
        if case == "complete":
            # The adapter holds inline totals until the terminal event so
            # a later standalone receipt can supersede them without double billing.
            assert seen[2].finish_reason == "tool_calls"
            assert seen[2].tool_calls[0].name == "lookup"
            assert seen[2].tool_calls[0].arguments_delta == "{}"
            assert all(not (c.prompt_tokens or c.completion_tokens) for c in seen[:3])
            receipt = seen[3]
            assert (receipt.prompt_tokens, receipt.completion_tokens) == (4, 2)
            assert not (receipt.content or receipt.thinking_content or receipt.tool_calls or receipt.finish_reason)
            assert result.usage["prompt_tokens"] == 4 and result.usage["completion_tokens"] == 2
        if case == "idle":
            assert result.error_code == "MODEL_TIMEOUT"
    finally:
        await session.close()


@pytest.mark.parametrize("mode", ["chat", "search", "disabled", "loop", "ban", "choice", "review", "plan_facts"])
async def test_kie_host(environment, mode):
    from schemas.message import TextPart
    from services.adapters.kie.chat_adapter import KieChatAdapter
    from services.adapters.kie.client import KieClient
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor
    from services.handlers.chat.execution_engine import _read_turn
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from services.handlers.chat.stream_setup import prepare_chat_stream

    wire = []
    adapter = KieChatAdapter(KieClient("test"), "gemini-3-pro")
    adapter.client._client = client(wire, {"id": "a", "created": 1, "credits_consumed": 1.25,
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]})
    environment.configure(adapter)
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text="test")],
        user_id="user", conversation_id="conv", task_id="task", model_id=adapter.model_id,
        permission_mode="auto", needs_google_search=mode in {"search", "disabled"},
        params={}, context_anchor=object())
    session = prepared.model_gateway
    try:
        if mode in {"review", "plan_facts"}:
            from services.model_gateway import ModelGatewayError
            with pytest.raises(ModelGatewayError) as error:
                await _read_turn(prepared, [FUNCTION], asyncio.Event(), CollectingExecutionSink(),
                                 StreamTotals(), [], None, task_review=True if mode == "review" else mode)
            assert "max_tokens" in str(error.value.original)
            assert not wire and prepared.consumed_attempt is None
            return
        if mode == "choice":
            from services.model_gateway import ModelGatewayError
            with pytest.raises(ModelGatewayError, match="KIE_TOOL_CHOICE_UNSUPPORTED"):
                await _collect_stream_response(session, messages=MESSAGES, tools=[FUNCTION], tool_choice="none")
            assert not wire
            return
        if mode == "ban":
            hosted = adapter.create_google_search_tool()
            local = hosted.model_dump(exclude_none=True)
            result = await _collect_stream_response(session, messages=MESSAGES,
                tools=[FUNCTION, hosted, local], enable_builtin_tools=False)
            assert wire[0]["tools"] == [FUNCTION, local]
            assert not result.attempt_context.tool_offer.hosted
            assert result.attempt_context.tool_offer.tools == wire[0]["tools"]
            return
        if mode == "loop":
            host = ToolLoopExecutor(session, None, [], LoopConfig(3, 10000, 5), LoopStrategy())
            await host._stream_one_turn(MESSAGES, [FUNCTION])
        else:
            host = prepared
            prepared.empty_output_retried = mode == "disabled"
            await _read_turn(prepared, [FUNCTION], asyncio.Event(), CollectingExecutionSink(), StreamTotals(), [], None)
        offer = host.consumed_attempt.tool_offer
        assert len(wire) == 1 and wire[0].get("tools", []) == offer.tools
        assert bool(offer.hosted) == (mode == "search")
        assert bool(offer.functions) == (mode != "disabled")
        assert session.last_result.usage["api_credits"] == 1.25
    finally:
        await session.close()


@pytest.mark.parametrize("planner", [True, False])
async def test_kie_non_stream_and_restrictions(planner):
    from services.adapters.kie.chat_adapter import KieChatAdapter
    from services.adapters.kie.client import KieClient

    model = "gpt-5-6-luna" if planner else "gemini-3-pro"
    adapter = KieChatAdapter(KieClient("test"), model)
    wire = []
    event = {"status": "completed", "output": []} if planner else {
        "id": "a", "created": 1, "choices": [{"index": 0, "delta": {"content": "ok"}}]}
    adapter.client._client = client(wire, event, sync=True)
    try:
        with pytest.raises(ValueError, match="KIE_TOOL_CHOICE_UNSUPPORTED"):
            await adapter.chat_sync(messages=MESSAGES, tools=[FUNCTION], tool_choice="none")
        with pytest.raises(ValueError, match="mutually exclusive|PLANNER_OPTIONS_UNSUPPORTED"):
            await adapter.chat_sync(messages=MESSAGES, tools=[FUNCTION], response_format={"type": "json_object"})
        assert not wire
        result = await adapter.chat_sync(messages=MESSAGES, reasoning_effort="medium", tools=[] if planner else [FUNCTION])
        assert result.tool_offer.tools == wire[0].get("tools", [])
        assert len(wire) == 1
        if not planner:
            hosted = adapter.create_google_search_tool()
            local = hosted.model_dump(exclude_none=True)
            result = await adapter.chat_sync(messages=MESSAGES, tools=[hosted, local], enable_builtin_tools=False)
            assert wire[-1]["tools"] == [local] == result.tool_offer.tools
            assert not result.tool_offer.hosted
    finally:
        await adapter.close()


async def test_kie_responses_no_tools():
    from services.adapters.kie.chat_adapter import KieChatAdapter
    from services.adapters.kie.client import KieClient

    wire = []
    adapter = KieChatAdapter(KieClient("test"), "gpt-5-6-luna")

    def handle(request):
        wire.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
            text='data: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":13,"output_tokens":2}}}\n\n')

    adapter.client._client = httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle))
    session, *_ = setup(adapter, models=(adapter.model_id, "qwen3.8-flash"))
    try:
        result = await _collect_stream_response(session, messages=MESSAGES, reasoning_effort="medium")
        assert result.attempt_context.tool_offer.tools == [] and "tools" not in wire[0]
        assert result.prompt_tokens == 13 and result.completion_tokens == 2
    finally:
        await session.close()


async def test_legacy_turn_uses_final_parameters_after_client_acquisition():
    from unittest.mock import AsyncMock, MagicMock
    from services.handlers.chat.stream_session import read_stream_turn, StreamTotals
    from tests.test_chat_stream_session import _delivery

    wire = []
    adapter = dash(wire, "deepseek-v4-pro")
    tool = {"type": "function", "function": {**FUNCTION["function"]}}
    acquire = adapter._get_client

    async def delayed_client():
        await asyncio.sleep(0)
        tool["function"]["description"] = "changed before encoding"
        return await acquire()

    adapter._get_client = delayed_client
    session, *_ = setup(adapter, models=(adapter.model_id, "qwen3.8-flash"))
    websocket = MagicMock()
    websocket.is_cancelled.return_value = False
    websocket.send_to_task_or_user = AsyncMock()
    try:
        turn = await read_stream_turn(adapter=session, messages=MESSAGES, stream_kwargs={"tools": [tool]},
            thinking_effort=None, thinking_mode=None, delivery=_delivery(), totals=StreamTotals(),
            content_blocks=[], websocket=websocket, save_accumulated=AsyncMock())
        assert not turn.tool_calls and turn.text == "ok"
        assert turn.consumed_attempt.tool_offer.tools == wire[0]["tools"] == [tool]
    finally:
        await session.close()


async def test_hosted_activity_does_not_generate_local_call():
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor

    wire = []
    item = {"type": "web_search_call", "id": "search", "status": "completed", "action": {"queries": ["x"]}}
    events = [{"type": "response.output_item.done", "output_index": 0, "item": item}, terminal([item])]

    def handle(request):
        wire.append(json.loads(request.content))
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events))

    adapter = DashScopeChatAdapter("test", "qwen3.8-flash")
    adapter._client = httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle))
    session, *_ = setup(adapter, models=(adapter.model_id, "deepseek-v4-pro"))
    loop = ToolLoopExecutor(session, None, [], LoopConfig(3, 10000, 5), LoopStrategy())
    try:
        calls, *_ = await loop._stream_one_turn(MESSAGES, [SEARCH])
        assert not calls and loop._builtin_executed
        assert not loop.consumed_attempt.tool_offer.functions
        assert list(loop.consumed_attempt.tool_offer.hosted) == wire[0]["tools"]
        assert len(wire) == 1
    finally:
        await session.close()


@pytest.mark.parametrize("model", ["gemini-3-pro", "gemini-3-flash"])
@pytest.mark.parametrize("propose", [False, True])
async def test_scheduled_kie_default_loop(monkeypatch, tmp_path, model, record_property, propose):
    from unittest.mock import MagicMock
    from core.config import get_settings
    from services.adapters.kie.client import KieClient
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.model_gateway import ModelGateway
    from tests.test_scheduled_task_agent_integration import FakeToolExecutor, make_task

    wire, rounds = [], []
    settings = get_settings()
    monkeypatch.setattr(settings, "agent_loop_model", model)
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path))
    monkeypatch.setattr("services.adapters.factory._resolve_ai_key", lambda *_: "offline")
    gateway = ModelGateway()
    monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: gateway)
    from services.agent.agent_result import AgentResult
    executor = FakeToolExecutor(results={"code_execute": AgentResult(status="success", summary="mock code_execute result")})
    monkeypatch.setattr("services.agent.tool_executor.ToolExecutor", lambda *a, **kw: executor)

    arguments = {"code": "print(2)", "description": "计算"}

    def handle(request):
        wire.append(json.loads(request.content))
        choice = {"index": 0, "delta": {"content": "完成"}, "finish_reason": "stop"}
        if propose and len(wire) == 1:
            call = {"index": 0, "id": "calc", "type": "function",
                    "function": {"name": "code_execute", "arguments": json.dumps(arguments)}}
            choice = {"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
        event = {"id": "a", "created": 1, "choices": [choice]}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")

    async def transport(kie):
        if kie._client is None:
            kie._client = httpx.AsyncClient(base_url="https://example.org", transport=httpx.MockTransport(handle))
        return kie._client

    monkeypatch.setattr(KieClient, "_get_client", transport)
    agent = ScheduledTaskAgent(MagicMock(), make_task())
    build = agent._build_tool_loop

    def observe(*args):
        loop, ctx = build(*args)
        read = loop._stream_one_turn

        async def observe_round(*args, **kwargs):
            result = await read(*args, **kwargs)
            rounds.append((loop.config.thinking_mode, loop.consumed_attempt, loop.model_gateway.last_result))
            return result

        monkeypatch.setattr(loop, "_stream_one_turn", observe_round)
        return loop, ctx

    monkeypatch.setattr(agent, "_build_tool_loop", observe)
    try:
        result = await agent.execute()
        assert result.status == "success", (result.error_message, len(wire))
        assert len(wire) == len(rounds) == (2 if propose else 1)
        assert result.text == "完成"
        if propose:
            receipt, = [m for m in wire[1]["messages"] if m["role"] == "tool"]
            assert receipt["tool_call_id"] == "calc"
            assert "mock code_execute result" in receipt["content"]
            proposal, = [m for m in wire[1]["messages"] if m.get("tool_calls")]
            assert proposal["role"] == "assistant"
            assert proposal["tool_calls"] == [{"id": "calc", "type": "function",
                                               "function": {"name": "code_execute", "arguments": json.dumps(arguments)}}]
        assert len({ctx.request_id for _, ctx, _ in rounds}) == len(rounds)
        assert len({ctx.attempt_id for _, ctx, _ in rounds}) == len(rounds)
        for body, (mode, ctx, outcome) in zip(wire, rounds, strict=True):
            assert mode == "enabled"
            assert body["thinking_mode"] == "default" and body["reasoning_effort"] == "high"
            assert body["tools"] and body["tools"] == ctx.tool_offer.tools
            attempt, = outcome.attempts
            assert ctx.model_id == model and ctx.attempt_id == attempt.context.attempt_id
            assert ctx.request_id == outcome.request_id
            record_property("round", json.dumps({
                "model": model, "request": ctx.request_id, "attempt": ctx.attempt_id,
                "mode": mode, "wire_mode": body["thinking_mode"], "usage": outcome.usage,
                "tools": [tool["name"] for tool in ctx.tool_offer.functions],
            }))
        assert executor.calls == ([("code_execute", arguments)] if propose else [])
    finally:
        await gateway.close()


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mode", [None, "enabled", "default", "deep_think", "disabled", "invalid"])
async def test_kie_thinking_contract(stream, mode):
    from services.adapters.kie.chat_adapter import KieChatAdapter
    from services.adapters.kie.client import KieClient
    from services.model_reasoning import ReasoningUnsupportedError

    wire = []
    adapter = KieChatAdapter(KieClient("test"), "gemini-3-pro")
    adapter.client._client = client(wire, {"id": "a", "created": 1,
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}, sync=not stream)

    async def call():
        options = dict(messages=MESSAGES, thinking_mode=mode, reasoning_effort="low", tools=[FUNCTION])
        if stream:
            return [chunk async for chunk in adapter.stream_chat(**options)]
        return await adapter.chat_sync(**options)

    try:
        if mode in {"disabled", "invalid"}:
            with pytest.raises(ReasoningUnsupportedError if mode == "disabled" else ValueError):
                await call()
            assert not wire
            return
        await call()
        body, = wire
        assert body["reasoning_effort"] == "low" and body["tools"] == [FUNCTION]
        if mode is None:
            assert "thinking_mode" not in body
        else:
            assert body["thinking_mode"] == ("default" if mode == "enabled" else mode)
    finally:
        await adapter.close()


async def test_same_session_hosted_search_hard_disable_then_restore():
    wire = []
    session, *_ = setup(dash(wire), models=('qwen3.8-flash', 'deepseek-v4-pro'))
    try:
        for enabled in (True, False, True):
            chunks = [chunk async for chunk in session.stream_chat(
                messages=MESSAGES, tools=[SEARCH] if enabled else [], enable_builtin_tools=enabled)]
            offer = consumed_functions(chunks[-1].attempt_context)
            assert bool(wire[-1].get('tools')) == enabled
            assert offer.hosted == ({'web_search'} if enabled else set())
            assert not offer.functions and not any(chunk.tool_calls for chunk in chunks)
        assert len(wire) == 3
    finally:
        await session.close()


@pytest.mark.parametrize("case", ["matched", "wrong", "missing", "failed", "declared", "extractor"])
@pytest.mark.parametrize("thinking", ["enabled", "disabled"])
async def test_hosted_search_source_from_wire_to_delivery(case, thinking):
    from types import SimpleNamespace
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor
    from tests.test_scheduled_delivery_32 import gate
    from tests.test_scheduled_goals_31 import compile_plan, target

    expected = "https://example.org/approved"
    url = "https://example.org/other" if case == "wrong" else expected
    item = {"type": "web_extractor_call" if case == "extractor" else "web_search_call", "id": "shared",
            "status": "failed" if case == "failed" else "completed",
            "action": {"sources": [] if case == "missing" else [{"url": url}]}}
    wire = []

    def handle(request):
        wire.append(json.loads(request.content))
        if not request.url.path.endswith("responses"):
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, text="data: " + json.dumps(
            terminal([] if case == "declared" else [item])) + "\n\n")

    adapter = DashScopeChatAdapter("test", "qwen3.8-flash")
    adapter._client = httpx.AsyncClient(base_url="https://example.org", transport=httpx.MockTransport(handle))
    session, *_ = setup(adapter, models=(adapter.model_id, "deepseek-v4-pro"))
    loop = ToolLoopExecutor(session, SimpleNamespace(execution_mode="scheduled"), [],
                            LoopConfig(3, 10000, 5, thinking_mode=thinking), LoopStrategy())
    try:
        calls, text, *_ = await loop._stream_one_turn(MESSAGES, [SEARCH])
        assert not calls and len(wire) == 1
        hosted = ["web_search"] + (["web_extractor"] if thinking == "enabled" else [])
        assert sorted(tool["type"] for tool in wire[0]["tools"]) == sorted(hosted)
        sourced = case in {"matched", "wrong"} or (case == "extractor" and thinking == "enabled")
        assert loop.consumed_attempt.tool_offer.tools == wire[0]["tools"]
        rows = list(loop._builtin_events.values())
        if case == "declared":
            assert not rows
        else:
            row, = rows
            assert row["attempt_id"] == loop.consumed_attempt.attempt_id
            assert row["tool_call_id"] == "shared" and row["origin"] == "builtin"
            assert row["sources"] == ([url] if sourced else [])
        assert (url in text) == sourced
        for allowed in (False, True):
            plan = compile_plan(target(sources=[expected], allow_builtin=allowed))
            assert gate(plan, *rows, text=expected)["passed"] is (allowed and sourced and url == expected)
        fixed = compile_plan(target(sources=[expected], allow_builtin=True), required=True)
        assert not gate(fixed, *rows, text=expected)["passed"]
        previous = loop.consumed_attempt.attempt_id
        calls, text, *_ = await loop._stream_one_turn(MESSAGES, [])
        assert not calls and len(wire) == 2 and not wire[1].get("tools")
        assert loop.consumed_attempt.attempt_id != previous
        assert not loop._builtin_events and not loop._builtin_executed and url not in text
    finally:
        await session.close()
