"""通道无关 Chat 执行内核单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.tool_runtime_support import sampled_attempt
import pytest

from schemas.message import TextPart
from services.handlers.chat.execution_engine import (
    ChatExecutionRequest,
    _actor_tool_preview_id,
    _stable_actor_tool_call_id,
    _actor_tool_completion_command_id,
    _build_replay_context,
    _execute_tools,
    _initial_model_round,
    _read_turn,
    _REPEATED_TOOL_CALL_NUDGE,
    _RepeatedToolCallGuard,
    _run_loop,
    _stop_repeated_tool_calls,
    execute_chat,
)
from services.conversation_commands import SafePoint
from services.tools.runtime_context import catalog_context
from services.conversation_commands import CommandType, ConversationCommand
from services.conversation_turn_runtime import ConversationTurnRuntime
from services.model_gateway import ModelCallRequest, ModelGatewaySession


def _request() -> ChatExecutionRequest:
    return ChatExecutionRequest(
        content=[TextPart(text="你好")],
        user_id="user-1",
        conversation_id="conv-1",
        task_id="task-1",
        message_id="output-1",
        model_id="model-1",
        context_anchor=object(),
    )


async def test_read_turn_projects_legacy_interruption_notices_without_changing_saved_messages():
    from services.adapters.types import StreamChunk
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals

    old_tool = "[系统: 用户在工具 'generate_image' 执行完成前中断了对话。该工具结果未知，请视为未成功。]"
    old_system = (
        "[任务恢复] 此任务在 约 5 分钟前 被用户中断。可能未完成，请重新评估任务上下文。\n\n"
        "注意：如果之前调用的工具没有收到结果，请假设该工具未成功执行；根据当前需要判断是否重试。"
    )
    original = [
        {"role": "tool", "tool_call_id": "original-call", "content": old_tool},
        {"role": "system", "content": old_system},
        {"role": "user", "content": "继续"},
    ]
    received = []

    async def stream_chat(**kwargs):
        received.extend(kwargs["messages"])
        yield StreamChunk(content="正在核实原任务。", finish_reason="stop")

    prepared = SimpleNamespace(adapter=SimpleNamespace(stream_chat=stream_chat),
                               messages=original, stream_kwargs={})
    await _read_turn(prepared, [], asyncio.Event(), CollectingExecutionSink(), StreamTotals(), [], runtime=None)
    assert received[0]["tool_call_id"] == "original-call"
    assert "原操作状态待核实" in received[0]["content"]
    assert "约 5 分钟前" in received[1]["content"]
    assert "状态不明时不重复提交" in received[1]["content"]
    assert received[2] == original[2]
    assert [m["content"] for m in original] == [old_tool, old_system, "继续"]


class _PauseStore:
    def __init__(self, ready: asyncio.Event):
        self.ready = ready

    async def load_pending(self, *, task_id: str, execution_token: str):
        if not self.ready.is_set():
            return []
        return [ConversationCommand(
            command_id="pause-event",
            command_type=CommandType.PAUSE,
            conversation_id="conv-1",
            task_id=task_id,
            turn_id="turn-1",
        )]

    async def acknowledge(self, **_kwargs):
        return None


def test_actor_tool_call_id_is_stable_for_same_model_round_and_arguments():
    first = _stable_actor_tool_call_id(
        "turn-1", 0, 0, "erp_execute", '{"a":1}',
    )
    second = _stable_actor_tool_call_id(
        "turn-1", 0, 0, "erp_execute", '{"a":1}',
    )
    different_args = _stable_actor_tool_call_id(
        "turn-1", 0, 0, "erp_execute", '{"a":2}',
    )

    assert first == second
    assert first != different_args
    assert first.startswith("actor-call:turn-1:round:0:index:0:")


def test_actor_tool_call_id_separates_model_rounds():
    first_round = _actor_tool_preview_id("turn-1", 0, 0)
    second_round = _actor_tool_preview_id("turn-1", 1, 0)

    assert first_round == _actor_tool_preview_id("turn-1", 0, 0)
    assert first_round != second_round
    assert second_round == "actor-call:turn-1:round:1:index:0"


def test_replay_uses_next_model_round_and_supports_legacy_payloads():
    assert _initial_model_round(None) == 0
    assert _initial_model_round({"next_model_round": 4}) == 4
    assert _initial_model_round({"turn_index": 2}) == 3
    assert _initial_model_round({"next_model_round": -1}) == 0

    payload = _build_replay_context(
        [], [], 2, next_model_round=3,
    )
    assert payload["next_model_round"] == 3


def test_repeated_tool_call_guard_normalizes_json_and_restores_checkpoint():
    guard = _RepeatedToolCallGuard()
    first = [{"name": "erp_agent", "arguments": '{"b":2,"a":1}'}]
    same_call = [{"name": "erp_agent", "arguments": '{ "a": 1, "b": 2 }'}]

    assert guard.observe(first) == "continue"
    assert guard.observe(same_call) == "nudge"

    checkpoint = _build_replay_context(
        [], [], 1, repeated_tool_call_guard=guard,
    )
    restored = _RepeatedToolCallGuard.from_replay_context(checkpoint)
    assert restored.observe(first) == "stop"


def test_actor_tool_completion_command_id_is_bounded_and_stable():
    tool_call_ids = [f"actor-call:turn-1:{index}:" + "x" * 120 for index in range(8)]

    first = _actor_tool_completion_command_id("task-1", "turn-1", tool_call_ids)
    second = _actor_tool_completion_command_id("task-1", "turn-1", tool_call_ids)
    reordered = _actor_tool_completion_command_id(
        "task-1", "turn-1", list(reversed(tool_call_ids))
    )

    assert first == second
    assert first != reordered
    assert len(first) <= 200
    assert first.startswith("tool-batch:task-1:turn-1:8:")


@pytest.mark.asyncio
async def test_actor_tool_preview_is_emitted_before_arguments_finish():
    tools = [{"type": "function", "function": {"name": "erp_agent", "parameters": {"type": "object"}}}]

    async def stream_chat(**_kwargs):
        attempt = sampled_attempt(_kwargs["tools"])
        yield SimpleNamespace(
            attempt_context=attempt,
            content=None,
            thinking_content=None,
            tool_calls=[SimpleNamespace(
                index=0,
                id="provider-call-1",
                name="erp_agent",
                arguments_delta="",
            )],
            prompt_tokens=0,
            completion_tokens=0,
            credits_consumed=None,
            finish_reason=None,
        )
        yield SimpleNamespace(
            attempt_context=attempt,
            content=None,
            thinking_content=None,
            tool_calls=[SimpleNamespace(
                index=0,
                id=None,
                name=None,
                arguments_delta='{"query":"近三天订单"}',
            )],
            prompt_tokens=0,
            completion_tokens=0,
            credits_consumed=None,
            finish_reason="tool_calls",
        )

    class Sink:
        def __init__(self):
            self.added = []
            self.updated = []

        async def on_thinking(self, _text):
            return None

        async def on_text(self, _text):
            return None

        async def on_block(self, block):
            self.added.append(dict(block))

        async def on_block_update(self, block):
            self.updated.append(dict(block))

    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=SimpleNamespace(stream_chat=stream_chat),
        messages=[],
        stream_kwargs={},
    )
    runtime = ConversationTurnRuntime(
        conversation_id="conv-1",
        task_id="task-1",
        turn_id="turn-1",
        cancellation_event=asyncio.Event(),
    )
    sink = Sink()
    blocks = []

    _, _, calls, previewed_ids = await _read_turn(
        prepared,
        tools,
        asyncio.Event(),
        sink,
        SimpleNamespace(
            text="",
            thinking="",
            usage={"prompt_tokens": 0, "completion_tokens": 0},
            chunk_count=0,
            last_finish_reason=None,
        ),
        blocks,
        runtime,
    )

    assert sink.added == [{
        "type": "tool_step",
        "tool_name": "erp_agent",
        "tool_call_id": "actor-call:turn-1:round:0:index:0",
        "execution_status": "not_started",
        "status": "running",
    }]
    assert sink.updated == []
    assert calls[0]["id"] == "actor-call:turn-1:round:0:index:0"
    assert calls[0]["arguments"] == '{"query":"近三天订单"}'
    assert previewed_ids == {"actor-call:turn-1:round:0:index:0"}


@pytest.mark.asyncio
async def test_actor_tool_preview_uses_model_round_for_same_index():
    tools = [{"type": "function", "function": {"name": "erp_agent", "parameters": {"type": "object"}}}]

    async def stream_chat(**_kwargs):
        attempt = sampled_attempt(_kwargs["tools"])
        yield SimpleNamespace(
            attempt_context=attempt,
            content=None,
            thinking_content=None,
            tool_calls=[SimpleNamespace(
                index=0,
                id="provider-call-reused",
                name="erp_agent",
                arguments_delta='{"query":"same index"}',
            )],
            prompt_tokens=0,
            completion_tokens=0,
            credits_consumed=None,
            finish_reason="tool_calls",
        )

    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=SimpleNamespace(stream_chat=stream_chat),
        messages=[],
        stream_kwargs={},
    )
    runtime = ConversationTurnRuntime(
        conversation_id="conv-1",
        task_id="task-1",
        turn_id="turn-1",
        cancellation_event=asyncio.Event(),
    )

    def totals():
        return SimpleNamespace(
            text="",
            thinking="",
            usage={"prompt_tokens": 0, "completion_tokens": 0},
            chunk_count=0,
            last_finish_reason=None,
        )

    first_blocks = []
    _, _, first_calls, _ = await _read_turn(
        prepared, tools, asyncio.Event(), SimpleNamespace(
            on_thinking=AsyncMock(), on_text=AsyncMock(), on_block=AsyncMock(),
        ), totals(), first_blocks, runtime, model_round=0,
    )
    second_blocks = []
    _, _, second_calls, _ = await _read_turn(
        prepared, tools, asyncio.Event(), SimpleNamespace(
            on_thinking=AsyncMock(), on_text=AsyncMock(), on_block=AsyncMock(),
        ), totals(), second_blocks, runtime, model_round=1,
    )

    assert first_calls[0]["id"] != second_calls[0]["id"]
    assert first_blocks[0]["tool_call_id"] != second_blocks[0]["tool_call_id"]


@pytest.mark.asyncio
async def test_run_loop_advances_model_round_identity_independently_of_budget_turn(
    monkeypatch,
):
    read_rounds = []
    completed_rounds = []

    async def fake_read_turn(*_args, **kwargs):
        read_rounds.append(kwargs["model_round"])
        return "", "", [{
            "id": f"call-{len(read_rounds)}",
            "name": "erp_agent",
            "arguments": "{}",
        }], set()

    async def fake_execute_tools(*, handler, **kwargs):
        completed_rounds.append(kwargs["next_model_round"])
        if len(completed_rounds) == 2:
            prepared.budget.stop_reason = "max_turns"

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._read_turn", fake_read_turn,
    )
    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._execute_tools",
        fake_execute_tools,
    )
    budget = SimpleNamespace(stop_reason=None, turns_used=0)
    budget.use_turn = lambda: setattr(
        budget, "turns_used", budget.turns_used + 1,
    )
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        budget=budget,
        core_tools=[],
        tool_context=SimpleNamespace(
            discovered_tools=set(),
            build_context_prompt=lambda: "",
        ),
        messages=[],
        permission=SimpleNamespace(
            mode=SimpleNamespace(value="auto"),
            need_exit_attachment=False,
            get_reminder=lambda _turn: "",
        ),
    )
    handler = SimpleNamespace(org_id="org-1")

    await _run_loop(
        handler=handler,
        request=_request(),
        prepared=prepared,
        cancellation_event=asyncio.Event(),
        sink=SimpleNamespace(),
        totals=SimpleNamespace(),
        blocks=[],
        runtime=None,
    )

    assert read_rounds == [0, 1]
    assert completed_rounds == [1, 2]


@pytest.mark.asyncio
async def test_run_loop_nudges_then_stops_repeated_tool_calls(monkeypatch):
    read_turns = 0
    executed = []

    async def fake_read_turn(*_args, **_kwargs):
        nonlocal read_turns
        read_turns += 1
        return "", "", [{
            "id": f"call-{read_turns}",
            "name": "erp_agent",
            "arguments": '{"query":"库存"}',
        }], set()

    async def fake_execute_tools(*, repeated_tool_call_nudge, **_kwargs):
        executed.append(repeated_tool_call_nudge)

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_tool_turn",
        lambda **_kwargs: [],
    )
    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._read_turn", fake_read_turn,
    )
    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._execute_tools",
        fake_execute_tools,
    )
    budget = SimpleNamespace(stop_reason=None, turns_used=0)
    budget.use_turn = lambda: setattr(budget, "turns_used", budget.turns_used + 1)
    prepared = SimpleNamespace(
        budget=budget,
        core_tools=[],
        tool_context=SimpleNamespace(discovered_tools=set()),
        messages=[],
        permission=SimpleNamespace(mode=SimpleNamespace(value="auto")),
        execution_context=catalog_context("org-1"),
    )
    blocks = []
    sink = SimpleNamespace(on_block=AsyncMock())

    await _run_loop(
        handler=SimpleNamespace(org_id="org-1"),
        request=_request(),
        prepared=prepared,
        cancellation_event=asyncio.Event(),
        sink=sink,
        totals=SimpleNamespace(text=""),
        blocks=blocks,
        runtime=None,
    )

    assert read_turns == 3
    assert executed == [None, _REPEATED_TOOL_CALL_NUDGE]
    assert blocks[-1]["type"] == "text"
    assert "连续重复" in blocks[-1]["text"]


@pytest.mark.asyncio
async def test_repeated_tool_call_stop_finalizes_actor_preview():
    call = {
        "id": "actor-call:turn-1:round:2:index:0",
        "name": "erp_agent",
        "arguments": "{}",
    }
    blocks = [{
        "type": "tool_step",
        "tool_name": "erp_agent",
        "tool_call_id": call["id"],
        "status": "running",
    }]
    sink = SimpleNamespace(on_block_update=AsyncMock(), on_block=AsyncMock())
    totals = SimpleNamespace(text="")

    await _stop_repeated_tool_calls(
        calls=[call],
        previewed_call_ids={call["id"]},
        blocks=blocks,
        sink=sink,
        totals=totals,
    )

    assert blocks[0]["status"] == "error"
    assert "连续重复" in blocks[0]["output"]
    sink.on_block_update.assert_awaited_once_with(blocks[0])
    assert blocks[-1]["type"] == "text"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name, accepted, has_receipt, is_error, terminal", [
    ("erp_agent", True, True, False, False),
    ("generate_image", True, True, False, True),
    ("generate_image", True, False, False, False),
    ("generate_image", False, True, False, False),
    ("generate_image", True, True, True, False),
])
async def test_actor_tool_preview_is_updated_before_tool_execution(
    monkeypatch, tool_name, accepted, has_receipt, is_error, terminal,
):
    order = []

    class Sink:
        def __init__(self):
            self.added = []
            self.updated = []

        async def on_block(self, block):
            self.added.append(dict(block))

        async def on_block_update(self, block):
            order.append("update")
            self.updated.append(dict(block))

    async def execute_tool_calls(*_args, **_kwargs):
        order.append("execute")
        call = _args[0][0]
        from services.agent.agent_result import AgentResult
        metadata = {"accepted": accepted}
        if has_receipt:
            metadata["task_id"] = "49bfee30-2c71-490a-bf45-b9c613a7763e"
        result = AgentResult(summary="工具结果", status="error" if is_error else "success",
                             metadata=metadata)
        return [(call, result, is_error, "工具结果")]

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.compact_tool_context",
        lambda **_kwargs: asyncio.sleep(0),
    )
    handler = SimpleNamespace(
        _execute_tool_calls=execute_tool_calls,
        _get_conv_source=lambda _conversation_id: "web",
        _pending_emit_payloads=[],
    )
    call = {
        "id": "actor-call:turn-1:round:0:index:0",
        "name": tool_name,
        "arguments": '{"query":"近三天订单"}',
    }
    blocks = [{
        "type": "tool_step",
        "tool_name": tool_name,
        "tool_call_id": call["id"],
        "status": "running",
    }]
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        permission=SimpleNamespace(mode=SimpleNamespace(value="auto")),
        messages=[],
        budget=SimpleNamespace(),
        tool_context=SimpleNamespace(
            update_from_batch=lambda *_args: None,
            build_context_prompt=lambda: None,
        ),
    )
    request = SimpleNamespace(
        task_id="task-1",
        conversation_id="conv-1",
        message_id="message-1",
        user_id="user-1",
    )

    await _execute_tools(
        handler=handler,
        request=request,
        prepared=prepared,
        turn=0,
        turn_text="",
        calls=[call],
        previewed_call_ids={call["id"]},
        cancellation_event=asyncio.Event(),
        sink=Sink(),
        blocks=blocks,
        runtime=None,
        repeated_tool_call_nudge=_REPEATED_TOOL_CALL_NUDGE,
    )

    assert handler._terminal_image_pending is terminal
    assert getattr(prepared, "image_receipt_seen", False) is terminal
    assert order == ["update", "execute"]
    assert len(blocks) == 1
    assert prepared.messages[-2]["role"] == "tool"
    assert prepared.messages[-1] == {
        "role": "system",
        "content": _REPEATED_TOOL_CALL_NUDGE,
    }


@pytest.mark.asyncio
async def test_execute_chat_collects_usage_and_closes_adapter(monkeypatch):
    async def stream_chat(**_kwargs):
        yield SimpleNamespace(
            content="你好",
            thinking_content=None,
            tool_calls=None,
            prompt_tokens=3,
            completion_tokens=2,
            credits_consumed=None,
            finish_reason="stop",
        )

    adapter = SimpleNamespace(
        stream_chat=stream_chat,
        close=AsyncMock(),
    )
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=adapter,
        permission=SimpleNamespace(
            mode=SimpleNamespace(value="auto"),
            need_exit_attachment=False,
            get_reminder=lambda _turn: "",
        ),
        core_tools=[],
        stream_kwargs={},
        tool_context=SimpleNamespace(
            discovered_tools=set(),
            build_context_prompt=lambda: "",
        ),
        messages=[],
        budget=SimpleNamespace(
            stop_reason=None,
            turns_used=0,
            use_turn=lambda: None,
        ),
    )

    def use_turn():
        prepared.budget.turns_used += 1

    prepared.budget.use_turn = use_turn

    async def fake_prepare(**_kwargs):
        return prepared

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_chat_stream",
        fake_prepare,
    )
    handler = SimpleNamespace(
        org_id="org-1",
        _adapter=None,
        _calculate_credits=lambda usage: usage["completion_tokens"],
    )
    runtime = ConversationTurnRuntime(
        conversation_id="conv-1",
        task_id="task-1",
        turn_id="turn-1",
        cancellation_event=asyncio.Event(),
    )

    result = await execute_chat(
        handler=handler,
        request=_request(),
        runtime=runtime,
    )

    assert result.parts[0].text == "你好"
    assert result.usage == {
        "prompt_tokens": 3,
        "completion_tokens": 2,
    }
    assert result.credits_cost == 2
    adapter.close.assert_awaited_once()
    assert runtime.last_safe_point is SafePoint.AFTER_MODEL
    assert len(runtime.applied_commands) == 1


@pytest.mark.asyncio
async def test_execute_chat_stops_before_provider_when_cancelled(monkeypatch):
    adapter = SimpleNamespace(close=AsyncMock())
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=adapter,
        permission=SimpleNamespace(need_exit_attachment=False, mode=SimpleNamespace(value="auto")),
        core_tools=[],
        stream_kwargs={},
        tool_context=SimpleNamespace(discovered_tools=set()),
        messages=[],
        budget=SimpleNamespace(stop_reason=None, turns_used=0),
    )

    async def fake_prepare(**_kwargs):
        return prepared

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_chat_stream",
        fake_prepare,
    )
    event = asyncio.Event()
    event.set()
    handler = SimpleNamespace(org_id=None, _adapter=None)

    with pytest.raises(asyncio.CancelledError):
        await execute_chat(
            handler=handler,
            request=_request(),
            cancellation_event=event,
        )

    adapter.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_chat_external_cancel_closes_pending_provider_task(monkeypatch):
    provider_started = asyncio.Event()
    provider_cancelled = asyncio.Event()
    unhandled = []
    loop = asyncio.get_running_loop()
    previous_exception_handler = loop.get_exception_handler()
    loop.set_exception_handler(
        lambda _loop, context: unhandled.append(context),
    )

    async def stream_chat(**_kwargs):
        provider_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            provider_cancelled.set()
            raise
        raise RuntimeError("provider task escaped after outer cancellation")
        yield  # pragma: no cover

    adapter = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    session = ModelGatewaySession(
        adapter,
        ModelCallRequest(model_id="model-1", task_id="task-1"),
    )
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        model_gateway=session,
        permission=SimpleNamespace(need_exit_attachment=False, mode=SimpleNamespace(value="auto")),
        core_tools=[],
        stream_kwargs={},
        tool_context=SimpleNamespace(discovered_tools=set()),
        messages=[],
        budget=SimpleNamespace(
            stop_reason=None,
            turns_used=0,
            use_turn=lambda: None,
        ),
    )

    async def fake_prepare(**_kwargs):
        return prepared

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_chat_stream",
        fake_prepare,
    )
    handler = SimpleNamespace(
        org_id=None,
        _adapter=None,
        _calculate_credits=lambda _usage: 0,
    )
    execution = asyncio.create_task(
        execute_chat(handler=handler, request=_request()),
    )
    try:
        await asyncio.wait_for(provider_started.wait(), timeout=0.2)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution

        await asyncio.wait_for(provider_cancelled.wait(), timeout=0.2)
        await asyncio.sleep(0)
        adapter.close.assert_awaited_once()
        assert not unhandled
    finally:
        loop.set_exception_handler(previous_exception_handler)


@pytest.mark.asyncio
async def test_execute_chat_interrupts_waiting_provider_when_command_arrives(monkeypatch):
    provider_started = asyncio.Event()

    async def stream_chat(**_kwargs):
        provider_started.set()
        await asyncio.Event().wait()
        yield SimpleNamespace(
            content="never reached",
            thinking_content=None,
            tool_calls=None,
            prompt_tokens=0,
            completion_tokens=0,
            credits_consumed=None,
            finish_reason="stop",
        )

    adapter = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=adapter,
        permission=SimpleNamespace(need_exit_attachment=False, mode=SimpleNamespace(value="auto")),
        core_tools=[],
        stream_kwargs={},
        tool_context=SimpleNamespace(discovered_tools=set()),
        messages=[],
        budget=SimpleNamespace(
            stop_reason=None,
            turns_used=0,
            use_turn=lambda: None,
        ),
    )

    async def fake_prepare(**_kwargs):
        return prepared

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_chat_stream",
        fake_prepare,
    )
    handler = SimpleNamespace(org_id=None, _adapter=None)
    runtime = ConversationTurnRuntime(
        conversation_id="conv-1",
        task_id="task-1",
        turn_id="turn-1",
        cancellation_event=asyncio.Event(),
        execution_token="token-1",
        command_store=_PauseStore(provider_started),
    )
    runtime.start_command_watcher(interval_seconds=0.01)
    try:
        execution = asyncio.create_task(
            execute_chat(
                handler=handler,
                request=_request(),
                runtime=runtime,
            )
        )
        await asyncio.wait_for(provider_started.wait(), timeout=0.2)
        with pytest.raises(Exception) as error:
            await asyncio.wait_for(execution, timeout=0.2)
        assert error.type.__name__ == "ConversationPauseRequested"
        adapter.close.assert_awaited_once()
    finally:
        await runtime.stop_command_watcher()


@pytest.mark.asyncio
async def test_execute_chat_preserves_thinking_as_structured_part(monkeypatch):
    async def stream_chat(**_kwargs):
        yield SimpleNamespace(
            content=None,
            thinking_content="分析中",
            tool_calls=None,
            prompt_tokens=1,
            completion_tokens=1,
            credits_consumed=0,
            finish_reason=None,
        )
        yield SimpleNamespace(
            content="结论",
            thinking_content=None,
            tool_calls=None,
            prompt_tokens=0,
            completion_tokens=0,
            credits_consumed=None,
            finish_reason="stop",
        )

    adapter = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    budget = SimpleNamespace(stop_reason=None, turns_used=0)

    def use_turn():
        budget.turns_used += 1

    budget.use_turn = use_turn
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        adapter=adapter,
        permission=SimpleNamespace(
            mode=SimpleNamespace(value="auto"),
            need_exit_attachment=False,
            get_reminder=lambda _turn: "",
        ),
        core_tools=[],
        stream_kwargs={},
        tool_context=SimpleNamespace(
            discovered_tools=set(),
            build_context_prompt=lambda: "",
        ),
        messages=[],
        budget=budget,
    )

    async def fake_prepare(**_kwargs):
        return prepared

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine.prepare_chat_stream",
        fake_prepare,
    )
    handler = SimpleNamespace(
        org_id=None,
        _adapter=None,
        _calculate_credits=lambda _usage: 0,
    )

    result = await execute_chat(handler=handler, request=_request())

    assert [part.type for part in result.parts] == ["thinking", "text"]
    assert result.parts[0].text == "分析中"
    assert result.parts[1].text == "结论"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_attr", ["_terminal_form_pending", "_terminal_change_set_pending", "_terminal_image_pending"])
async def test_form_result_stops_tool_loop_before_a_second_model_turn(monkeypatch, terminal_attr):
    """结构化操作结果发出后，不让模型再自行描述提交状态。"""
    read_turns = 0

    async def fake_read_turn(*_args, **_kwargs):
        nonlocal read_turns
        read_turns += 1
        return "", "", [{
            "id": "call-1",
            "name": "manage_scheduled_task",
            "arguments": "{}",
        }], set()

    async def fake_execute_tools(*, handler, **_kwargs):
        setattr(handler, terminal_attr, True)

    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._read_turn", fake_read_turn,
    )
    monkeypatch.setattr(
        "services.handlers.chat.execution_engine._execute_tools", fake_execute_tools,
    )

    budget = SimpleNamespace(stop_reason=None, turns_used=0)
    budget.use_turn = lambda: setattr(budget, "turns_used", budget.turns_used + 1)
    prepared = SimpleNamespace(
        execution_context=catalog_context("org-1"),
        budget=budget,
        core_tools=[],
        tool_context=SimpleNamespace(discovered_tools=set()),
        messages=[],
        permission=SimpleNamespace(need_exit_attachment=False, mode=SimpleNamespace(value="auto")),
    )
    handler = SimpleNamespace(org_id="org-1", _terminal_form_pending=False)

    await _run_loop(
        handler=handler,
        request=_request(),
        prepared=prepared,
        cancellation_event=asyncio.Event(),
        sink=SimpleNamespace(),
        totals=SimpleNamespace(),
        blocks=[],
        runtime=None,
    )

    assert read_turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "ask", "plan"])
@pytest.mark.parametrize("attempted", [False, True])
async def test_bounded_empty_reply_is_platform_only(monkeypatch, mode, attempted):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals

    requests = []

    async def stream_chat(**kwargs):
        requests.append(dict(kwargs, messages=list(kwargs["messages"])))
        assert len(requests) <= 2
        if attempted and len(requests) == 2:
            yield StreamChunk(tool_calls=[ToolCallDelta(0, "again", "generate_image", "{}")])
        yield StreamChunk(content="", finish_reason="stop")

    dispatch = AsyncMock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr("services.handlers.chat.execution_engine._execute_tools", dispatch)
    offered = [{"type": "function", "function": {"name": "generate_image"}}] if attempted else []
    monkeypatch.setattr("services.handlers.chat.execution_engine.prepare_tool_turn", lambda **kw: offered)
    budget = SimpleNamespace(stop_reason=None, turns_used=int(attempted))
    budget.use_turn = lambda: setattr(budget, "turns_used", budget.turns_used + 1)
    original = {"role": "user", "content": "只说明已有结果"}
    prepared = SimpleNamespace(
        adapter=SimpleNamespace(stream_chat=stream_chat), stream_kwargs={"enable_builtin_tools": True},
        budget=budget, core_tools=[], messages=[dict(original)],
        tool_context=SimpleNamespace(discovered_tools=set()),
        permission=SimpleNamespace(mode=SimpleNamespace(value=mode)),
        execution_context=catalog_context("org-1"),
    )
    blocks = [{"type": "tool_step", "status": "completed", "output": "private-data"},
              {"type": "tool_step", "status": "error", "output": "secret-diagnostic"}] if attempted else []
    totals = StreamTotals()
    await _run_loop(handler=SimpleNamespace(org_id="org-1"), request=_request(),
                    prepared=prepared, cancellation_event=asyncio.Event(),
                    sink=CollectingExecutionSink(), totals=totals, blocks=blocks, runtime=None)
    dispatch.assert_not_awaited()
    assert len(requests) == 2
    assert totals.text == blocks[-1]["text"] and totals.text
    assert "secret" not in totals.text and "private" not in totals.text
    retry = requests[-1]
    assert [m for m in retry["messages"] if m["role"] == "user"] == [original]
    assert retry["messages"][-1]["role"] == "system"
    assert retry["tools"] == [] and retry["enable_builtin_tools"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["together", "before", "after"])
async def test_public_text_is_sealed_at_the_tool_boundary(timing):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.handlers.chat.stream_session import StreamTotals

    tools = [{"type": "function", "function": {"name": "file_search", "parameters": {"type": "object"}}}]
    async def stream_chat(**kwargs):
        attempt = sampled_attempt(kwargs["tools"])
        call = ToolCallDelta(index=0, id="read", name="file_search", arguments_delta='{"keyword":"合同"}')
        if timing == "before":
            yield StreamChunk(attempt_context=attempt, content="先查")
            yield StreamChunk(attempt_context=attempt, content="找文件。")
        yield StreamChunk(attempt_context=attempt, content="先查找文件。" if timing == "together" else None,
                          tool_calls=[call], finish_reason=None if timing == "after" else "tool_calls")
        if timing == "after":
            yield StreamChunk(attempt_context=attempt, content="先查找文件。", finish_reason="tool_calls")

    prepared = SimpleNamespace(execution_context=catalog_context("org-1"),
        adapter=SimpleNamespace(stream_chat=stream_chat), messages=[], stream_kwargs={})
    runtime = ConversationTurnRuntime(conversation_id="conv-1", task_id="task-1", turn_id="turn-1",
                                      cancellation_event=asyncio.Event())
    sink = SimpleNamespace(on_thinking=AsyncMock(), on_text=AsyncMock(), on_block=AsyncMock())
    blocks = []
    totals = StreamTotals()
    text, _, calls, _ = await _read_turn(prepared, tools, asyncio.Event(), sink, totals, blocks, runtime)
    assert text == totals.text == "先查找文件。"
    assert blocks[-1]["tool_call_id"] == calls[0]["id"]
    assert [b["type"] for b in blocks] == (["tool_step"] if timing == "after" else ["text", "tool_step"])
    assert [c.args[0] for c in sink.on_block.await_args_list] == blocks
