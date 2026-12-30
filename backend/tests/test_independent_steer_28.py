"""Interrupt between actual tool completions, audit, delivery and a new model request."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import AsyncMock
import pytest

from services.agent.agent_result import AgentResult
from services.agent.loop_hooks import ToolAuditHook
from services.conversation_state import ConversationStopRequested, ConversationPauseRequested
from services.handlers.chat import execution_engine as engine
from tests.test_tool_loop_parallel import _make_executor, _make_hook_ctx, _tc

pytestmark = pytest.mark.asyncio


def loop_fixture(monkeypatch):
    loop = _make_executor()
    ctx = _make_hook_ctx(task_id="task")
    loop.hooks = [ToolAuditHook()]
    audit = []

    async def append(db, row):
        audit.append(row)

    monkeypatch.setattr("services.agent.tool_audit.record_tool_audit", append)
    calls = [_tc(cid, "local_stock_query", json.dumps({"product_code": cid})) for cid in ["a", "b"]]
    return loop, ctx, audit, calls


@pytest.mark.parametrize("kind", ["empty", "partial", "accepted", "uncertain", "not_accepted"])
async def test_parallel_steer_preserves_actual_receipt(monkeypatch, kind):
    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    done = []

    async def handler(name, args):
        cid = args["product_code"]
        if cid == "a":
            await asyncio.wait_for(b.wait(), 1)
        done.append(cid)
        if cid == "b":
            b.set()
            return AgentResult(
                "receipt-b",
                status=kind if kind in ("empty", "partial") else "success",
                metadata={} if kind in ("empty", "partial") else {"submission_state": kind},
            )
        return AgentResult("receipt-a")

    b = asyncio.Event()
    loop.executor.handler.side_effect = handler

    def steer(task):
        if len(done) == 2 and not seen:
            seen.append("revise")
            return "revise"

    seen = []
    monkeypatch.setattr("services.websocket_manager.ws_manager.check_steer", steer)
    await loop._execute_tools(calls, [], "", ctx, 17, 23)
    await asyncio.sleep(0)
    assert done == ["b", "a"]
    assert ctx.messages[-1]["content"] == "revise"
    tools = [m for m in ctx.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tools] == ["a", "b"]
    assert [e.tool_call_id for e in audit] == ["a", "b"]
    assert sum(e.prompt_tokens for e in audit) == 17 and sum(e.completion_tokens for e in audit) == 23
    assert "receipt-b" in tools[1]["content"], tools[1]
    assert (
        tools[1]["_business_facts"]["business_status"]
        == dict(
            empty="empty", partial="partial", accepted="waiting", uncertain="unknown", not_accepted="error"
        )[kind]
    )


async def test_rejection_must_keep_its_original_position(monkeypatch):
    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    calls.insert(1, _tc("invalid", "local_stock_query", "{"))
    await loop._execute_tools(calls, [], "", ctx)
    assert loop.executor.handler.await_count == 2
    assert [m["tool_call_id"] for m in ctx.messages if m["role"] == "tool"] == ["a", "invalid", "b"]


@pytest.mark.parametrize(
    "exc", [ConversationStopRequested, ConversationPauseRequested, asyncio.CancelledError]
)
async def test_finished_sibling_keeps_audit_on_interruption(monkeypatch, exc):
    from services.agent import tool_loop_helpers

    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    invoke = tool_loop_helpers.invoke_tool_result_with_cache
    done = asyncio.Event()

    async def run(*args, **kwargs):
        if kwargs["call_id"] == "a":
            await asyncio.wait_for(done.wait(), 1)
            raise exc()
        result = await invoke(*args, **kwargs)
        done.set()
        return result

    monkeypatch.setattr(tool_loop_helpers, "invoke_tool_result_with_cache", run)
    with pytest.raises(exc):
        await loop._execute_tools(calls, [], "", ctx, 13, 17)
    await asyncio.sleep(0)
    assert done.is_set() and loop.executor.handler.await_count == 1
    assert [entry.tool_call_id for entry in audit].count("b") == 1


@pytest.mark.parametrize("stage", ["steer", "reverse", "cancel", "restart"])
async def test_chat_delivers_actual_pairs_before_steer_and_cancel(monkeypatch, stage):
    from tests.test_chat_request_updates import setup, change, capture, restored
    from tests.test_chat_input_facts import isolated_tools
    from tests.tool_runtime_support import sampled_attempt
    from core.config import get_settings
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import request_window

    r, p, h, q = setup("按原始数据分别求两次和")
    registry = tools.build_legacy_catalog()
    specs, handlers, effects = isolated_tools("sum_values")
    for spec in specs:
        registry.register(spec)
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, registry)
    monkeypatch.setattr(
        "services.permissions.checker.PermissionChecker.check_many",
        AsyncMock(return_value={"fixture.calculate"}),
    )
    p.execution_context = replace(
        p.execution_context,
        authorization_snapshot={"permissions": {"fixture.calculate": True}},
        authorized_tool_names=frozenset({"sum_values"}),
    )
    p.core_tools = [registry.require("sum_values").to_schema()]
    p.stream_kwargs = {}
    settings = get_settings().model_copy(
        update=dict(
            intent_router_enabled=True,
            skill_catalog_enabled=False,
            skill_runtime_enabled=False,
            skill_recommendations_enabled=False,
        )
    )
    monkeypatch.setattr("core.config.get_settings", lambda: settings)
    monkeypatch.setattr(engine, "prepare_chat_stream", AsyncMock(return_value=p))
    service = tools.ToolExecutionService(registry, tools.ToolDispatcher(handlers))
    seen = []
    cancelled = []
    sent = []
    event = asyncio.Event()

    async def on_cancel(messages, blocks, *rest):
        cancelled.append(deepcopy(messages))

    q = replace(q, on_cancel=on_cancel)

    async def model(**kwargs):
        seen.append(deepcopy(kwargs["messages"]))
        attempt = sampled_attempt(kwargs["tools"], kwargs.get("tool_choice"))
        if len(seen) == 1:
            yield StreamChunk(
                attempt_context=attempt,
                finish_reason="tool_calls",
                tool_calls=[
                    ToolCallDelta(
                        index=i,
                        id=cid,
                        name="sum_values",
                        arguments_delta=json.dumps({"numbers": [11 + i, 10]}),
                    )
                    for i, cid in enumerate(["aa", "bb"])
                ],
            )
        else:
            yield StreamChunk(attempt_context=attempt, content="已收到补充", finish_reason="stop")

    async def run(batch, *args, **kwargs):
        rows = []
        sent.extend(c["id"] for c in batch)
        assert len(set(sent)) == 2
        for c in batch:
            args = json.loads(c["arguments"])
            result = await service.execute(
                tools.ToolCall(c["id"], c["name"], args),
                replace(p.execution_context, check_input=request_window.input_guard(r)),
            )
            assert result.decision.outcome == "allow"
            rows.append((c, result, False, result.raw))
        if stage == "cancel":
            event.set()
        else:
            capture(r, change(r, "只取第二项"), change(r, "只取第二项"))
        return rows[::-1] if stage == "reverse" else rows

    p.adapter.stream_chat = model
    h._execute_tool_calls.side_effect = run
    if stage == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await engine.execute_chat(handler=h, request=q, runtime=r, cancellation_event=event)
        messages = cancelled[0]
    else:
        await engine.execute_chat(handler=h, request=q, runtime=r, cancellation_event=event)
        messages = seen[1]
        if stage == "restart":
            r, p, h, q = await restored(r, p, q)
            await engine._inject_runtime_steers(r, p)
            messages = p.messages
    assert effects == [21, 22]
    tools_seen = [(m["tool_call_id"], m["content"]) for m in messages if m.get("role") == "tool"]
    assert [cid for cid, _ in tools_seen] == sent, tools_seen
    assert all(value in content for value, (_, content) in zip(("21", "22"), tools_seen))
    if stage != "cancel":
        assert sum(m["content"] == "只取第二项" for m in messages if m.get("role") == "user") == 2


@pytest.mark.parametrize("revise", [True, False])
async def test_serial_boundary_distinguishes_unstarted(monkeypatch, revise):
    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    monkeypatch.setattr(
        loop.executor.tool_runtime, "batches", lambda stream: tuple((False, (call,)) for call in stream)
    )
    done = []

    async def handler(name, args):
        done.append(args["product_code"])
        return AgentResult("receipt-" + done[-1])

    loop.executor.handler.side_effect = handler
    seen = []

    def steer(task):
        if revise and done and not seen:
            seen.append("revise")
            return "revise"

    monkeypatch.setattr("services.websocket_manager.ws_manager.check_steer", steer)
    await loop._execute_tools(calls, [], "", ctx, 17, 23)
    await asyncio.sleep(0)
    assert done == (["a"] if revise else ["a", "b"])
    msgs = [m for m in ctx.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in msgs] == ["a", "b"]
    assert "receipt-a" in msgs[0]["content"]
    if revise:
        assert "receipt-b" not in msgs[1]["content"] and ctx.messages[-1]["content"] == "revise"
    else:
        assert "receipt-b" in msgs[1]["content"]


@pytest.mark.parametrize("timing", ["pending", "during_start", "exit", "invalid"])
async def test_steer_before_dispatch_does_not_consume_old_goal(monkeypatch, timing):
    from services.agent.loop_hooks import LoopHook
    from services.websocket_manager import ws_manager

    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    ws_manager.register_steer_listener(ctx.task_id)
    try:
        if timing == "during_start":

            class StartHook(LoopHook):
                async def on_tool_start(self, ctx, tool_name, args):
                    await asyncio.sleep(0)
                    assert ws_manager.resolve_steer(ctx.task_id, "先确认")

            loop.hooks.append(StartHook())
        else:
            assert ws_manager.resolve_steer(ctx.task_id, "先确认")
        if timing == "exit":
            calls.insert(1, _tc("exit", "route_to_chat"))
        if timing == "invalid":
            calls = [_tc("bad", "local_stock_query", "{")]
        text = await loop._execute_tools(calls, [], "之前的结论", ctx)
        assert not text and not loop._exit_hit
        assert not audit and not ctx.tools_called
        loop.executor.handler.assert_not_awaited()
        assert [m["tool_call_id"] for m in ctx.messages if m["role"] == "tool"] == [c["id"] for c in calls]
        assert all(row["status"] == "not_dispatched" for row in loop._turn_receipts.values())
        assert ctx.messages[-1] == {"role": "user", "content": "先确认"}
        assert ws_manager.check_steer(ctx.task_id) is None
    finally:
        ws_manager.unregister_steer_listener(ctx.task_id)


@pytest.mark.parametrize("key", ["a", "", " "])
async def test_ambiguous_id_has_no_effect(monkeypatch, key):
    from services.handlers.chat.tool_loop import call_order

    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    before = deepcopy(ctx.messages)
    calls[-1]["id"] = key
    with pytest.raises(ValueError, match="tool call ID"):
        call_order(calls)
    with pytest.raises(ValueError, match="tool call ID"):
        await loop._execute_tools(calls, [], "", ctx)
    assert ctx.messages == before and not audit
    loop.executor.handler.assert_not_awaited()


@pytest.mark.parametrize("damage", ["duplicate", "missing", "foreign", "rename"])
async def test_invalid_chat_receipt_is_never_reattributed(damage):
    from services.handlers.chat.tool_loop import call_order, ordered_receipts

    calls = [_tc("a", "local_data"), _tc("b", "local_data")]
    frozen = call_order(calls)
    rows = [(c, "value", False, "value") for c in calls]
    if damage == "duplicate":
        rows.append(rows[0])
    elif damage == "missing":
        rows.pop()
    elif damage == "foreign":
        calls[1]["id"] = "c"
    else:
        calls[0]["name"] = "local_stock_query"
    with pytest.raises(ValueError, match="receipt"):
        ordered_receipts(frozen, rows)


async def test_later_batch_pause_keeps_returned_artifact_and_token_charge(monkeypatch):
    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    monkeypatch.setattr(
        loop.executor.tool_runtime, "batches", lambda stream: tuple((False, (call,)) for call in stream)
    )
    before = deepcopy(ctx.messages)

    async def handler(name, args):
        if args["product_code"] == "b":
            raise ConversationPauseRequested()
        return AgentResult(
            "first",
            emit_payloads=[{"kind": "file", "name": "one.csv", "url": "https://example.test/one.csv"}],
        )

    loop.executor.handler.side_effect = handler
    with pytest.raises(ConversationPauseRequested):
        await loop._execute_tools(calls, [], "", ctx, 13, 17)
    await asyncio.sleep(0)
    assert ctx.messages == before
    assert [(e.tool_call_id, e.prompt_tokens, e.completion_tokens) for e in audit] == [("a", 13, 17)]
    assert len(loop._emit_payloads) == 1
    assert [row["tool_call_id"] for row in loop._turn_receipts.values()] == ["a"]


@pytest.mark.parametrize("failure", ["artifact", "audit", "none"])
async def test_consumed_steer_survives_projection_failure(monkeypatch, failure):
    from services.websocket_manager import ws_manager

    loop, ctx, audit, calls = loop_fixture(monkeypatch)
    calls.insert(
        1, _tc("invalid", "local_stock_query", json.dumps({"product_code": "x", "user_id": "foreign"}))
    )
    effects = []

    async def handler(name, args):
        cid = args["product_code"]
        effects.append(cid)
        if cid == "b":
            assert ws_manager.resolve_steer(ctx.task_id, "revise")
        return AgentResult("receipt-" + cid)

    loop.executor.handler.side_effect = handler
    files = []

    def collect(result, name):
        files.append(result)
        if len(files) == 2 and failure == "artifact":
            ws_manager.register_steer_listener(ctx.task_id)
            assert ws_manager.resolve_steer(ctx.task_id, "later")
            raise RuntimeError("artifact")

    loop._register_result_files = collect
    original = loop.hooks[0].on_tool_end

    async def audit_hook(*args, **kw):
        await original(*args, **kw)
        if failure == "audit":
            raise RuntimeError("audit" if args[-1] == "a" else "secondary")

    loop.hooks[0].on_tool_end = audit_hook
    ws_manager.register_steer_listener(ctx.task_id)
    try:
        if failure == "none":
            await loop._execute_tools(calls, [], "", ctx, 13, 17)
            assert [m["tool_call_id"] for m in ctx.messages if m["role"] == "tool"] == ["a", "invalid", "b"]
        else:
            with pytest.raises(RuntimeError, match=failure):
                await loop._execute_tools(calls, [], "", ctx, 13, 17)
            assert not [m for m in ctx.messages if m["role"] == "tool"]
        await asyncio.sleep(0)
        assert sorted(effects) == ["a", "b"]
        assert len(files) == 2
        assert [entry.tool_call_id for entry in audit] == ["a", "b"]
        assert sum(e.prompt_tokens for e in audit) == 13 and sum(e.completion_tokens for e in audit) == 17
        assert all(id(tc) in loop._turn_receipts for tc in calls)
        assert [m["content"] for m in ctx.messages if m["role"] == "user"] == ["revise"]
        assert ws_manager.check_steer(ctx.task_id) == ("later" if failure == "artifact" else None)
    finally:
        ws_manager.unregister_steer_listener(ctx.task_id)
