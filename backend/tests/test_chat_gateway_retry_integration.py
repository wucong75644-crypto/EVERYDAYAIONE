"""Web/Actor → shared Chat kernel → real Gateway/RetryContext → original terminal owners."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from schemas.message import GenerationType, TextPart
from services.adapters.types import StreamChunk, CostEstimate
from services.conversation_execution import ConversationExecutionService, GenerationClaim
from services.handlers.chat.executor import ChatGenerationExecutor
from services.handlers.chat.public_output import CONTRACT, OPEN
from services.handlers.chat.stream_runner import LegacyStreamRequest, run_legacy_chat_stream
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat_handler import ChatHandler
from services.intent_router import RoutingDecision
from services.model_gateway import ModelGateway

A, B = "gemini-3-pro", "qwen3.8-flash"


def make_adapter(*steps, price=9):
    async def stream(**_kwargs):
        for step in steps:
            if isinstance(step, Exception):
                raise step
            yield step
    return SimpleNamespace(
        stream_chat=Mock(side_effect=stream), close=AsyncMock(),
        supports_google_search=False,
        estimate_cost_unified=Mock(return_value=CostEstimate(B, Decimal(0), price)),
    )


@pytest.fixture
def environment(monkeypatch):
    from services.handlers.chat import stream_setup
    handler = ChatHandler(MagicMock())
    handler.db.table().select().eq().maybe_single().execute.return_value.data = {"user_id": "user"}
    handler._build_llm_messages = AsyncMock(return_value=[{"role": "user", "content": "fixed"}])
    handler._record_breaker_result = Mock()
    handler._send_retry_notification = AsyncMock()
    handler._save_accumulated_content = AsyncMock()
    handler._save_accumulated_blocks = AsyncMock()
    handler._route_retry = AsyncMock(return_value=RoutingDecision(
        generation_type=GenerationType.CHAT, recommended_model=B,
    ))
    handler._calculate_credits = Mock(wraps=handler._calculate_credits)
    handler._deduct_directly = Mock()
    handler._dispatch_post_tasks = Mock()
    handler._record_knowledge_metric = AsyncMock()
    handler._extract_failure_knowledge = AsyncMock()
    handler.on_error = AsyncMock()
    async def complete(**kwargs):
        await handler._handle_credits_on_complete(
            {"user_id": "user", "model_id": B}, kwargs["credits_consumed"],
        )
    handler.on_complete = AsyncMock(side_effect=complete)
    monkeypatch.setattr(stream_setup, "_prepare_request_context", lambda *_args: SimpleNamespace(
        discovered_tools=set(), build_context_prompt=lambda: "",
    ))
    from services.handlers.permission_mode import PermissionMode
    monkeypatch.setattr(stream_setup, "_prepare_permission_and_tools", lambda *_args, **_kwargs: (PermissionMode("ask"), []))
    monkeypatch.setattr('services.knowledge_workspace.ai_journal.apply_preferences', AsyncMock(side_effect=lambda messages, *_: messages))
    events, sessions = [], []
    def configure(*adapters, max_concurrency=None):
        factory = Mock(side_effect=adapters)
        gateway = ModelGateway(adapter_factory=factory, event_publisher=SimpleNamespace(publish=events.append), max_concurrency=max_concurrency)
        original = gateway.open_chat
        def open_chat(request):
            session = original(request)
            sessions.append(session)
            return session
        gateway.open_chat = open_chat
        monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: gateway)
        return factory
    return SimpleNamespace(handler=handler, events=events, sessions=sessions, configure=configure)


def web_request():
    return LegacyStreamRequest(
        task_id="task", message_id="message", conversation_id="conv", user_id="user",
        content=[TextPart(text="hello")], model_id=A, params={"_is_smart_mode": True},
        permission_mode="ask", context_anchor=object(), thinking_mode="deep",
    )


def websocket():
    return SimpleNamespace(
        register_steer_listener=Mock(), register_cancel_listener=Mock(),
        unregister_steer_listener=Mock(), unregister_cancel_listener=Mock(),
        is_cancelled=Mock(return_value=False), check_steer=Mock(return_value=None),
        send_to_task_or_user=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("api_credits,expected", [(1.25, 3), (None, 7)])
async def test_web_fallback_settles_once_using_successful_model_usage(environment, api_credits, expected):
    first = make_adapter(ConnectionError("down"), price=99)
    second = make_adapter(StreamChunk(content=OPEN + "\nok", prompt_tokens=4, completion_tokens=2, credits_consumed=api_credits), price=7)
    factory = environment.configure(first, second)
    handler = environment.handler
    request = web_request()
    await run_legacy_chat_stream(handler=handler, request=request, websocket=websocket())
    assert factory.call_count == 2
    assert len(environment.sessions) == 1
    handler._build_llm_messages.assert_awaited_once()
    assert handler._build_llm_messages.call_args.kwargs["context_anchor"] is request.context_anchor
    assert handler._build_llm_messages.call_args.kwargs["permission_mode"] == "ask"
    assert second.stream_chat.call_args.kwargs["thinking_mode"] == "deep"
    handler.on_complete.assert_awaited_once()
    handler.on_error.assert_not_awaited()
    handler._deduct_directly.assert_called_once()
    assert handler._deduct_directly.call_args.kwargs["amount"] == expected
    handler._calculate_credits.assert_called_once_with({
        "prompt_tokens": 4, "completion_tokens": 2,
        **({"api_credits": api_credits} if api_credits is not None else {}),
    })
    first.estimate_cost_unified.assert_not_called()
    assert handler._dispatch_post_tasks.call_args.kwargs["model_id"] == B
    assert handler._dispatch_post_tasks.call_args.kwargs["retry_context"].failed_models == [A]
    assert handler._record_breaker_result.call_count == 2  # no duplicate Web finalizer record


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_web_failure_saves_partial_without_retry_or_charge(environment, partial):
    first = make_adapter(*([StreamChunk(content=OPEN + "\npartial", prompt_tokens=10, credits_consumed=2)] if partial else []), ConnectionError("down"))
    factory = environment.configure(first, make_adapter(ConnectionError("down again")))
    handler = environment.handler
    await run_legacy_chat_stream(handler=handler, request=web_request(), websocket=websocket())
    handler.on_complete.assert_not_awaited()
    handler.on_error.assert_awaited_once()
    handler._deduct_directly.assert_not_called()
    handler._calculate_credits.assert_not_called()
    assert factory.call_count == (1 if partial else 2)
    assert handler.on_error.call_args.kwargs["error_code"] == ("MODEL_PARTIAL_OUTPUT" if partial else "GENERATION_FAILED")
    if partial:
        handler._save_accumulated_content.assert_awaited_once_with("task", "partial")
        assert environment.sessions[0].last_result.usage["api_credits"] == 2


def actor_service(environment, monkeypatch, owned=True):
    from services.handlers.chat import executor as executor_module
    monkeypatch.setattr(executor_module, "resolve_execution_scope", AsyncMock(return_value=SimpleNamespace(
        actor_user_id="user", workspace_owner_id="user", personal_context_allowed=True,
    )))
    db = MagicMock()
    query = db.table.return_value
    query.update.return_value = query
    query.eq.return_value = query
    query.gt.return_value = query
    query.execute = AsyncMock(return_value=SimpleNamespace(data=[{"id": "task"}] if owned else []))
    sink = CollectingExecutionSink()
    sink.flush_progress = AsyncMock()
    executor = ChatGenerationExecutor(
        db, handler_factory=lambda _db: environment.handler, handler_db_factory=lambda: environment.handler.db,
        sink_factory=lambda *_args: sink,
    )
    executor._load_input_content = AsyncMock(return_value=([TextPart(text="hello")], [dict(type="text", text="hello")]))
    claim = GenerationClaim(
        task_id="task", execution_token="token", conversation_id="conv", turn_id="turn",
        input_message_id="input", base_context_revision=0, context_through_message_id=None,
        execution_attempt=1, execution_mode="serial",
    )
    task = {
        "id": "task", "conversation_id": "conv", "assistant_message_id": "message", "user_id": "user",
        "model_id": A, "request_params": {"_is_smart_mode": True, "permission_mode": "ask"},
    }
    service = ConversationExecutionService(db, executor)
    service._load_task = AsyncMock(return_value=task)
    service._rpc = AsyncMock(return_value={"outcome": "committed"})
    return service, claim, db, sink


@pytest.mark.asyncio
async def test_actor_uses_same_gateway_policy_and_commits_usage_once(environment, monkeypatch):
    factory = environment.configure(
        make_adapter(ConnectionError("down")),
        make_adapter(StreamChunk(content=OPEN + "\nok", prompt_tokens=4, completion_tokens=2, credits_consumed=1.25)),
    )
    service, claim, db, sink = actor_service(environment, monkeypatch)
    assert await service.execute_claim(claim) == {"outcome": "committed"}
    assert factory.call_count == 2 and sink.text == "ok"
    assert len(environment.sessions) == 1
    assert environment.sessions[0].retry_context.failed_models == [A]
    service._rpc.assert_awaited_once()
    name, params = service._rpc.call_args.args
    assert name == "commit_generation_turn"
    assert params["p_usage"].obj == {"prompt_tokens": 4, "completion_tokens": 2, "api_credits": 1.25}
    assert params["p_credits_cost"] == 3
    assert params["p_execution_token"] == "token"
    environment.handler.on_complete.assert_not_awaited()
    environment.handler._deduct_directly.assert_not_called()
    environment.handler._send_retry_notification.assert_not_awaited()
    query = db.table.return_value
    query.update.assert_called_once_with({"model_id": B})
    assert ("execution_token", "token") in [call.args for call in query.eq.call_args_list]
    assert ("status", "running") in [call.args for call in query.eq.call_args_list]
    assert query.gt.call_args.args[0] == "lease_expires_at"


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_actor_final_failure_uses_web_error_code_without_commit(environment, monkeypatch, partial):
    factory = environment.configure(
        make_adapter(*([StreamChunk(content=OPEN + "\npartial", credits_consumed=1.5)] if partial else []), ConnectionError("down")),
        make_adapter(ConnectionError("down again")),
    )
    service, claim, db, sink = actor_service(environment, monkeypatch)
    service._rpc.return_value = {"outcome": "failed"}
    assert await service.execute_claim(claim) == {"outcome": "failed"}
    service._rpc.assert_awaited_once()
    name, params = service._rpc.call_args.args
    assert name == "fail_generation_turn"
    assert params["p_error_code"] == ("MODEL_PARTIAL_OUTPUT" if partial else "GENERATION_FAILED")
    assert factory.call_count == (1 if partial else 2)
    environment.handler._deduct_directly.assert_not_called()
    environment.handler._calculate_credits.assert_not_called()
    if partial:
        sink.flush_progress.assert_awaited_once()
        assert sink.text == "partial"


@pytest.mark.asyncio
async def test_actor_ownership_loss_during_fallback_prevents_provider_and_terminal_write(environment, monkeypatch):
    factory = environment.configure(make_adapter(ConnectionError("down")))
    service, claim, db, sink = actor_service(environment, monkeypatch, owned=False)
    assert await service.execute_claim(claim) == {"outcome": "ownership_lost"}
    assert factory.call_count == 1
    service._rpc.assert_not_awaited()
    environment.handler._deduct_directly.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize("first_search,second_search", [(True, False), (False, True)])
@pytest.mark.parametrize("owner", ["user", "other"])
async def test_fallback_rebuilds_provider_search_tools_without_mutating_common_tools(environment, first_search, second_search, owner):
    environment.handler.db.table().select().eq().maybe_single().execute.return_value.data = {"user_id": owner}
    from dataclasses import replace
    first = make_adapter(ConnectionError("down"))
    second = make_adapter(StreamChunk(content=OPEN + "\nok"))
    search = {"type": "function", "function": {"name": "googleSearch"}}
    for provider, enabled in ((first, first_search), (second, second_search)):
        provider.supports_google_search = enabled
        provider.create_google_search_tool = Mock(return_value=search)
    environment.configure(first, second)
    await run_legacy_chat_stream(
        handler=environment.handler,
        request=replace(web_request(), needs_google_search=True),
        websocket=websocket(),
    )
    assert first.stream_chat.call_args.kwargs["tools"] == ([search] if first_search and owner == "user" else [])
    assert second.stream_chat.call_args.kwargs["tools"] == ([search] if second_search and owner == "user" else [])


@pytest.mark.parametrize("text_only", [False, True])
async def test_provider_search_respects_skill_ceiling_and_text_only_round(environment, text_only):
    from dataclasses import replace
    from services.handlers.chat.stream_setup import prepare_chat_stream
    adapter = make_adapter(StreamChunk(content="ok"))
    adapter.supports_google_search = True
    adapter.create_google_search_tool = Mock(return_value={"googleSearch": {}})
    environment.configure(adapter)
    p = await prepare_chat_stream(
        handler=environment.handler, content=[TextPart(text="test")], user_id="user",
        conversation_id="conv", task_id="task", model_id=A, permission_mode="auto",
        needs_google_search=True, params={}, context_anchor=object(),
    )
    try:
        if not text_only:
            p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
        async for _ in p.model_gateway.stream_chat(messages=p.messages, tools=[], enable_builtin_tools=not text_only):
            pass
    finally:
        await p.model_gateway.close()
    adapter.create_google_search_tool.assert_not_called()
    assert adapter.stream_chat.call_args.kwargs["tools"] == []


@pytest.mark.parametrize('model,limit,expected',[(B,4096,4096),(A,4096,None),(B,None,None)])
async def test_actor_setup_forwards_only_supported_explicit_output_limits(environment,model,limit,expected):
    from services.handlers.chat.stream_setup import prepare_chat_stream
    adapter=make_adapter(StreamChunk(content='ok'))
    environment.configure(adapter)
    p=await prepare_chat_stream(handler=environment.handler,content=[TextPart(text='test')],user_id='user',
        conversation_id='conv',task_id='task',model_id=model,permission_mode='auto',needs_google_search=False,
        params={} if limit is None else {'max_output_tokens':limit},context_anchor=object())
    try:
        assert p.stream_kwargs.get('max_tokens')==expected
        async for _ in p.model_gateway.stream_chat(messages=p.messages,tools=[],**p.stream_kwargs):pass
        assert adapter.stream_chat.call_args.kwargs.get('max_tokens')==expected
    finally:await p.model_gateway.close()


@pytest.fixture
def recovery_round(environment, monkeypatch):
    from copy import deepcopy
    from services.adapters.types import ToolCallDelta
    from services.agent.agent_result import AgentResult
    from services.agent.execution_budget import ExecutionBudget
    from services.handlers.chat.execution_engine import ChatExecutionRequest, execute_chat
    from services.handlers.chat import stream_setup
    from services.conversation_turn_runtime import ConversationTurnRuntime
    from services.conversation_commands import CommandType, ConversationCommand
    from services.handlers.permission_mode import PermissionMode
    from services.handlers.tool_loop_context import ToolLoopContext
    from services.tools import build_legacy_catalog

    handler = environment.handler
    handler._get_conv_source = lambda _: "web"
    async def dispatch(calls, *args, **kwargs):
        return [(c, AgentResult(summary="月报"), False, "月报") for c in calls]
    handler._execute_tool_calls = AsyncMock(side_effect=dispatch)
    search = build_legacy_catalog().require("file_search").to_schema()
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    monkeypatch.setattr("services.tools.runtime_context._check_identity", lambda *a: True)
    monkeypatch.setattr(stream_setup, "_prepare_request_context",
                        lambda *args: ToolLoopContext(org_id=None, agent_domain="general"))
    monkeypatch.setattr(stream_setup, "_prepare_permission_and_tools",
                        lambda mode, *a, **kw: (PermissionMode(mode), [search]))

    async def run(mode, replies, *, replay=None, steer=None, input_id="", turns=3, steer_at=1, managed=False, commit=False):
        seen, snapshots = [], []
        async def checkpoint(point, payload):
            if point.value == 'before_model' or (commit and point.value == 'before_commit'):
                snapshots.append(deepcopy(payload))
            return {"outcome": "saved"}

        monkeypatch.setattr(stream_setup, "_prepare_budget", lambda: ExecutionBudget(max_turns=turns))
        import hashlib
        from uuid import uuid4
        from services.task_execution.user_changes import UserChange, UserChanges
        from tests.test_model_directed_records import bootstrap

        task = bootstrap() if managed else None
        cid, tid, uid = ((str(task.conversation_id), str(task.task_id), str(task.actor_user_id))
                         if task else ("conv", "task", "user"))
        event = uuid4()
        runtime = ConversationTurnRuntime(conversation_id=cid, task_id=tid, turn_id="turn",
            cancellation_event=asyncio.Event(), replay_checkpoint_callback=checkpoint)
        if task:
            runtime.task_bootstrap = task
            change = UserChange(event_id=event, owner_task_id=task.task_id, message=steer,
                                message_sha256=hashlib.sha256(steer.encode()).hexdigest())
            runtime.task_user_change_capture = AsyncMock(return_value=UserChanges(
                root_task_id=task.task_id, items=(change,)))
        runtime.checkpoint_base = deepcopy(replay or {})

        async def stream(**kw):
            from services.model_tool_offer import sdk_offer
            sdk_offer(kw, 'fixture')
            seen.append(deepcopy(kw))
            if len(seen) == steer_at and steer:
                runtime.push(ConversationCommand("change", CommandType.STEER, cid, tid, event_id=str(event),
                    payload={"message": steer}))
                if steer_at == 2:
                    await asyncio.sleep(.05)
            value = replies[len(seen) - 1]
            if isinstance(value, Exception):
                raise value
            if value is None:
                yield StreamChunk(tool_calls=[ToolCallDelta(0, "search", "file_search", '{"keyword":"月报"}')],
                                  finish_reason="tool_calls")
            else:
                # Preserve genuinely empty responses and exercise the same
                # framing on normal, fallback and tool-free synthesis rounds.
                if value.strip():
                    assert any(m.get("role") == "system" and m.get("content") == CONTRACT
                               for m in kw["messages"])
                    value = OPEN + "\n" + value
                yield StreamChunk(content=value, finish_reason="stop")

        def adapter():
            provider = make_adapter()
            provider.stream_chat = stream
            provider.supports_google_search = True
            provider.create_google_search_tool = lambda: {"googleSearch": {}}
            return provider

        environment.configure(adapter(), adapter())
        req = ChatExecutionRequest(content=[TextPart(text="fixed")], user_id=uid, conversation_id=cid,
            task_id=tid, message_id="message", model_id=A, context_anchor=SimpleNamespace(input_message_id=input_id),
            permission_mode=mode, needs_google_search=True, calculate_credits=False, replay_context=replay,
            params={"_is_smart_mode": True})
        result = await execute_chat(handler=handler, request=req, runtime=runtime)
        if commit:
            from services.conversation_commands import SafePoint
            from services.handlers.chat.executor import serialize_content_parts
            await runtime.stop_command_watcher()
            await runtime.safe_point(SafePoint.BEFORE_COMMIT, replay_payload={
                **result.replay_context, "checkpoint_kind": "commit_ready",
                "result_content": serialize_content_parts(result.parts), "usage": result.usage,
                "credits_cost": result.credits_cost, "tool_digest": result.tool_digest})
        if managed:
            assert runtime.task_user_changes.items[0].delivered is (turns > 3)
        return seen, snapshots, [p.text for p in result.parts if p.type == "text"]

    return run


@pytest.mark.parametrize("mode", ["auto", "ask", "plan"])
@pytest.mark.parametrize("body", ["", "根据已有结果完成"])
async def test_recovery_round_budget(recovery_round, environment, mode, body):
    seen, _, text = await recovery_round(mode, ["", body])
    assert len(seen) == 2 and seen[0]["enable_builtin_tools"]
    assert "file_search" in [t["function"]["name"] for t in seen[0]["tools"] if "function" in t]
    assert seen[-1]["tools"] == [] and not seen[-1]["enable_builtin_tools"]
    assert text == [body or "本轮未能生成回复。"]
    environment.handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize("mode", ["auto", "ask", "plan"])
@pytest.mark.parametrize("legacy", ["empty_reply", "badargs", "extra", None])
async def test_recovery_round_replay(recovery_round, environment, mode, legacy):
    import json
    from pathlib import Path
    if legacy:
        # Actual 82f1fb1b BEFORE_MODEL after repeat, argument rejection or intervening valid call.
        payload = json.loads((Path(__file__).parent / f"fixtures/chat_legacy_{legacy}.json").read_text())
    else:
        _, checkpoints, _ = await recovery_round(mode, ["", "完成"])
        payload = checkpoints[-1]
    frozen = json.dumps(payload)
    for replies, answer in [([None], "本轮未能生成回复。"), ([ConnectionError("down"), "完成"], "完成")]:
        seen, _, text = await recovery_round(mode, replies, replay=payload)
        assert json.dumps(payload) == frozen
        assert len(seen) == len(replies)
        for kw in seen:
            assert not kw["tools"] and not kw["enable_builtin_tools"]
            assert [m["content"] for m in kw["messages"] if m["role"] == "user"] == ["fixed"]
        assert text == [answer]
    environment.handler._execute_tool_calls.assert_not_awaited()


async def test_recovery_round_new_input(recovery_round, environment):
    original = "请根据刚才的工具执行结果，直接告诉我结论。"
    _, points, _ = await recovery_round("auto", ["", "完成"])
    seen, _, text = await recovery_round("auto", ["新答案"], replay=points[-1], input_id="new")
    assert seen[0]["tools"] and text == ["新答案"]
    for steer in ("新的要求，请查找月报文件", original):
        environment.handler._execute_tool_calls.reset_mock()
        seen, _, text = await recovery_round("auto", ["", None, "查到月报"], steer=steer, turns=6)
        assert len(seen) == 3 and text == ["查到月报"]
        assert [m["content"] for m in seen[1]["messages"] if m["role"] == "user"] == ["fixed", steer]
        assert "file_search" in [t["function"]["name"] for t in seen[1]["tools"] if "function" in t]
        environment.handler._execute_tool_calls.assert_awaited_once()


async def test_recovery_round_preserves_authored_legacy_text(recovery_round):
    from pathlib import Path
    import json
    payload = json.loads((Path(__file__).parent / "fixtures/chat_legacy_empty_reply.json").read_text())
    # A real steer can have exactly the old wording. No empty model round preceded it.
    original = payload["messages"][-1]
    payload["messages"][-2:] = [original]
    payload["_model_responses_v1"].pop()
    payload["next_model_round"] = payload["turn_index"] = 2
    seen, _, text = await recovery_round("auto", ["确认"], replay=payload)
    assert text == ["确认"] and seen[0]["tools"]
    assert [m["content"] for m in seen[0]["messages"] if m["role"] == "user"] == ["fixed", original["content"]]


async def test_recovery_round_normal_budget_wrap_up_keeps_text_only(recovery_round, environment):
    seen, _, text = await recovery_round('auto', [None, '已核对月报'], turns=2)
    assert len(seen) == 2 and seen[0]['enable_builtin_tools']
    assert not seen[1]['tools'] and not seen[1]['enable_builtin_tools']
    assert text == ['已核对月报']
    environment.handler._execute_tool_calls.assert_awaited_once()


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("turns", [3, 6])
async def test_steer_during_summary(recovery_round, managed, turns):
    steer = "新问题核对月报"
    seen, _, text = await recovery_round("auto", ["", "旧回复", "新答案"], steer=steer,
                                         steer_at=2, managed=managed, turns=turns)
    assert not seen[1]["tools"] and not seen[1]["enable_builtin_tools"]
    if turns == 3:
        assert len(seen) == 2 and "尚未处理" in text[-1]
    else:
        assert len(seen) == 3 and seen[2]["tools"] and text == ["新答案"]
        assert [m["content"] for m in seen[2]["messages"] if m["role"] == "user"] == ["fixed", steer]


@pytest.mark.parametrize("legacy", [True, False])
async def test_same_text_steer_replayed_twice(recovery_round, legacy):
    import json
    from pathlib import Path
    original = "请根据刚才的工具执行结果，直接告诉我结论。"
    if legacy:
        payload = json.loads((Path(__file__).parent / "fixtures/chat_legacy_old-literal_after_empty.json").read_text())
    else:
        _, points, _ = await recovery_round("auto", [None, "", "答复"], steer=original, steer_at=2, turns=6)
        payload = points[-1]
    for _ in range(2):
        seen, points, _ = await recovery_round("auto", ["回答"], replay=payload, turns=6)
        assert [m["content"] for m in seen[0]["messages"] if m["role"] == "user"] == ["fixed", original]
        assert any(t.get("function", {}).get("name") == "file_search" for t in seen[0]["tools"])
        payload = points[-1]


@pytest.mark.parametrize("reply", ["已核实月报", "", "  ", None])
async def test_reserved_first_summary(recovery_round, environment, reply):
    seen, _, text = await recovery_round("auto", [None, "", reply])
    assert len(seen) == 3 and not seen[2]["tools"] and not seen[2]["enable_builtin_tools"]
    assert text == [(reply or "").strip() or "本轮未能生成回复。"]
    environment.handler._execute_tool_calls.assert_awaited_once()


@pytest.mark.parametrize("kind", ["edit", "same"])
@pytest.mark.parametrize("reason", ["stop", "length", "incomplete"])
async def test_legacy_steer_read_before_empty_response(recovery_round, environment, kind, reason):
    import json
    from pathlib import Path
    fixture = Path(__file__).parent / "fixtures" / f"chat_legacy_before_{kind}.json"
    payload = json.loads(fixture.read_text())
    payload["_model_responses_v1"][-1]["finish_reason"] = reason
    question = "请换成最近的季报" if kind == "edit" else "请根据刚才的工具执行结果，直接告诉我结论。"
    for _ in range(2):
        seen, points, text = await recovery_round("auto", [None], replay=payload, turns=8)
        assert len(seen) == 1 and not seen[0]["tools"] and not seen[0]["enable_builtin_tools"]
        assert [m["content"] for m in seen[0]["messages"] if m["role"] == "user"] == ["fixed", question]
        assert text == ["本轮未能生成回复。"]
        payload = points[-1]
    environment.handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("second, final", [("", "旧结果"), ("", ""), (None, "普通收尾")])
async def test_wrap_up_pending_input_in_commit_ready(recovery_round, environment, managed, second, final):
    steer = "先别下结论，请再看右边的月报"
    seen, points, text = await recovery_round("auto", [None, second, final], steer=steer,
                                             steer_at=3, managed=managed, commit=True)
    assert len(seen) == 3 and not seen[2]["tools"] and not seen[2]["enable_builtin_tools"]
    assert environment.handler._execute_tool_calls.await_count == (2 if second is None else 1)
    assert text == ["已收到补充要求，本轮执行预算已用完，补充要求尚未处理。"]
    payload = points[-1]
    assert payload["checkpoint_kind"] == "commit_ready"
    assert [p["text"] for p in payload["result_content"] if p["type"] == "text"] == text
    if managed:
        assert [x["message"] for x in payload["_task_user_changes"]["items"] if not x["delivered"]] == [steer]
    else:
        assert [m["content"] for m in payload["messages"] if m["role"] == "user"] == ["fixed", steer]


@pytest.mark.parametrize("sampled", [True, False])
async def test_legacy_completed_round_uses_sample_cursor_not_just_delivery(sampled):
    import json
    from copy import deepcopy
    from pathlib import Path
    from uuid import UUID
    from services.conversation_turn_runtime import ConversationTurnRuntime
    from services.handlers.chat import execution_engine as engine
    from services.task_execution.direct_loop import restore_plan
    from services.task_execution.request_window import input_revision
    from services.task_execution.user_changes import restore
    from tests.test_model_directed_records import bootstrap

    payload = json.loads((Path(__file__).parent / "fixtures/chat_legacy_direct_sampled.json").read_text())
    if not sampled:
        payload["_task_direct_seen"] = []
    task = str(UUID(int=701))
    runtime = ConversationTurnRuntime(conversation_id=str(UUID(int=702)), task_id=task,
        turn_id=str(UUID(int=705)), cancellation_event=asyncio.Event())
    runtime.task_bootstrap = bootstrap()
    runtime.task_user_changes = restore(payload, root_task_id=task, owner_task_id=task)
    restore_plan(runtime, payload)
    runtime.checkpoint_base = payload
    request = SimpleNamespace(replay_context=payload, context_anchor=SimpleNamespace(input_message_id=str(UUID(int=704))))
    messages = deepcopy(payload["messages"])
    guard = engine._RepeatedToolCallGuard.from_replay_context(payload)
    engine._project_legacy_recovery(messages, request, runtime, guard)
    original = runtime.task_user_changes.items[0]
    assert original.delivered
    assert [m["content"] for m in messages if m["role"] == "user"] == ["fixed", original.message]
    assert [m["input_revision"] for m in messages if engine._is_empty_notice(m)] == (
        [input_revision(runtime, request)] if sampled else [])
    assert len([m for m in payload["messages"] if m["role"] == "user"]) == 3


@pytest.mark.parametrize('limit', ['explain', 'partial_read', None])
async def test_retry_cannot_reintroduce_builtin_search(environment, limit):
    from dataclasses import replace
    from services.handlers.chat.stream_setup import prepare_chat_stream
    adapters = [make_adapter(ConnectionError('down')), make_adapter(StreamChunk(content='ok'))]
    for adapter in adapters:
        adapter.supports_google_search = True
        adapter.create_google_search_tool = Mock(return_value={'googleSearch': {}})
    environment.configure(*adapters)
    p = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='test')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=True, params={'_is_smart_mode': True}, context_anchor=object())
    try:
        p.execution_context = replace(p.execution_context, action_limit=limit,
                                      authorized_tool_names=frozenset() if limit is None else None)
        async for _ in p.model_gateway.stream_chat(messages=p.messages, tools=[], enable_builtin_tools=True):
            pass
        for adapter in adapters:
            adapter.stream_chat.assert_called_once()
            sent = adapter.stream_chat.call_args.kwargs
            assert not sent['tools'] and not sent['enable_builtin_tools']
            adapter.create_google_search_tool.assert_not_called()
    finally:
        await p.model_gateway.close()


@pytest.mark.parametrize("change", ["revoke", "explain", "expired", "snapshot", "failed", "owner_changed"])
async def test_second_attempt_intersects_live_tools(environment, change):
    from dataclasses import replace
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.tools import build_legacy_catalog
    from services.tools.resource_access import ResourceAccessBoundary

    first, second = make_adapter(), make_adapter(StreamChunk(content="ok"))
    environment.configure(first, second)
    p = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text="test")],
        user_id="user", conversation_id="conv", task_id="task", model_id=A,
        permission_mode="auto", needs_google_search=False, params={"_is_smart_mode":True}, context_anchor=object())
    names = ("web_search", "file_search")
    p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset(names),
        feature_flags={**p.execution_context.feature_flags, "file_workspace_enabled":True})
    async def fail(**kwargs):
        if change == "owner_changed":
            environment.handler.db.table().select().eq().maybe_single().execute.return_value.data = {"user_id": "other"}
        changes = dict(owner_changed={}, snapshot=dict(authorization_snapshot={"allowed_tools": ["file_search"]}),
                       failed=dict(authorization_snapshot={"access_denied_reason": "unavailable"}),
                       revoke=dict(authorized_tool_names=frozenset({"file_search"})),
                       explain=dict(action_limit="explain"),
                       expired=dict(resource_access=ResourceAccessBoundary((), "selection", True, 1).as_dict()))
        p.execution_context = replace(p.execution_context, **changes[change])
        raise ConnectionError("offline")
        yield
    first.stream_chat.side_effect = fail
    try:
        async for _ in p.model_gateway.stream_chat(messages=p.messages,
                tools=[build_legacy_catalog().require(n).to_schema() for n in names],
                tool_choice={"type":"function","function":{"name":"web_search"}}):
            pass
    finally:
        await p.model_gateway.close()
    assert len(first.stream_chat.call_args.kwargs["tools"]) == 2
    sent = second.stream_chat.call_args.kwargs
    assert [f["function"]["name"] for f in sent["tools"]] == {
        "owner_changed":[], "snapshot":["file_search"], "failed":[], "explain":[], "revoke":["file_search"], "expired":["web_search"]}[change]
    if change != "expired":
        assert not sent["enable_builtin_tools"]
        assert sent.get("tool_choice") in (None, "auto")


@pytest.mark.parametrize("grants", [(True, False), (True, True), (False, True)])
@pytest.mark.parametrize("change_owner", [False, True])
async def test_each_adapter_gets_receipts_and_tools_after_slot_wait(environment, monkeypatch, grants, change_owner):
    from copy import deepcopy
    from dataclasses import replace
    from services.file_resources import empty_search_sources
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.tools import build_legacy_catalog
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule

    first, second = make_adapter(ConnectionError("offline")), make_adapter(StreamChunk(content="ok"))
    environment.configure(first, second)
    p = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text="test")],
        user_id="user", conversation_id="conv", task_id="task", model_id=A,
        permission_mode="auto", needs_google_search=False, params={"_is_smart_mode": True}, context_anchor=object())
    granted = ResourceAccessBoundary((ResourceRule(("list",), directories=(".",)),), "selection", True)
    denied = ResourceAccessBoundary((), "selection", True)
    p.execution_context = replace(p.execution_context, resource_access=granted.as_dict(),
        feature_flags={**p.execution_context.feature_flags, "file_workspace_enabled": True})
    messages = [*p.messages, {"role": "assistant", "tool_calls": [
        {"id": "search", "type": "function", "function": {"name": "file_search", "arguments": '{"keyword":"合同"}' }}]},
        {"role": "tool", "tool_call_id": "search", "content": "private summary",
         "_workspace_sources": empty_search_sources(granted)}]
    original = deepcopy(messages)
    acquire = p.model_gateway._acquire_slot
    decisions = iter(grants)

    async def wait(*args):
        lease = await acquire(*args)
        allow = next(decisions)
        if change_owner:
            owner = "user" if allow else "other"
            environment.handler.db.table().select().eq().maybe_single().execute.return_value.data = {"user_id": owner}
        scope = granted if change_owner or allow else denied
        p.execution_context = replace(p.execution_context, resource_access=scope.as_dict())
        return lease

    monkeypatch.setattr(p.model_gateway, "_acquire_slot", wait)
    try:
        async for _ in p.model_gateway.stream_chat(messages=messages,
                tools=[build_legacy_catalog().require("file_search").to_schema()],
                tool_choice={"type": "function", "function": {"name": "file_search"}}):
            pass
    finally:
        await p.model_gateway.close()
    assert messages == original
    for adapter, allowed in zip((first, second), grants):
        sent = adapter.stream_chat.call_args.kwargs
        assert bool(sent["tools"]) == allowed
        assert isinstance(sent["tool_choice"], dict) == allowed
        receipt = sent["messages"][-1]
        assert "_workspace_sources" not in receipt and "private summary" not in receipt["content"]
        assert ("未找到" in receipt["content"]) == allowed
