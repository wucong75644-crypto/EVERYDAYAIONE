"""One actor, real media receipts and billing in disposable socket-only PostgreSQL."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from core.config import get_settings
from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
from core.exceptions import ValidationError
from core.local_db import LocalDBClient
from services.adapters.base import ImageGenerateResult, TaskStatus
from services.agent.agent_result import AgentResult
from services.agent.tool_executor import ToolExecutor
from services.conversation_commands import CommandType, ConversationCommand, SafePoint
from services.conversation_state import ConversationPauseRequested
from services.handlers.chat import execution_engine as engine
from services.handlers.chat.tool_loop import apply_tool_results, call_order, ordered_receipts
from services.handlers.chat_image_controls import ChatImageControls
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from services.task_execution import request_window as window
from services.task_execution.contracts import TaskError
from services.tools import ToolCall, ToolDispatcher, ToolExecutionService, build_legacy_catalog
from services.tools.argument_validation import ToolArgumentValidationError
from tests.test_chat_image_lifecycle_postgres import isolated_db, publish, worker_rpc  # noqa: F401
from tests.test_chat_request_updates import capture, change, restored, setup
from tests.test_task_execution_model_bridge import call


@pytest.fixture
def media(isolated_db, monkeypatch, tmp_path):
    actor, prepared, _, request = setup("分别生成三张 1:1 风景图，湖泊、山峰、森林。")
    token = str(uuid4())
    with psycopg.connect(isolated_db) as db:
        db.execute("INSERT INTO users(id,credits) VALUES (%s,100)", (request.user_id,))
        db.execute("INSERT INTO conversations(id,user_id) VALUES (%s,%s)", (actor.conversation_id, request.user_id))
        db.execute("""INSERT INTO tasks(id,user_id,conversation_id,type,status,delivery_context,execution_token,
            turn_id,input_message_id,base_context_revision,request_params)
            VALUES (%s,%s,%s,'chat','running','{"actor":true}',%s,%s,%s,0,'{}')""",
            (actor.task_id, request.user_id, actor.conversation_id, token, actor.turn_id,
             request.context_anchor.input_message_id))
        db.execute("""INSERT INTO messages(id,conversation_id,role,content,status,context_revision)
            VALUES (%s,%s,'user',%s,'completed',0)""", (request.context_anchor.input_message_id,
            actor.conversation_id, Jsonb([dict(type="text", text=request.content[0].text)])))
    settings = get_settings().model_copy(update=dict(chat_image_async_enabled=True, file_workspace_root=str(tmp_path)))
    monkeypatch.setattr("core.config.get_settings", lambda: settings)
    monkeypatch.setattr("api.deps.get_task_limit_service", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr("services.websocket_manager.ws_manager.send_to_task_or_user", AsyncMock())
    raw = LocalDBClient(psycopg.conninfo.make_conninfo(isolated_db, user="everydayai"), min_size=1, max_size=3)
    try:
        runtime = ScopedDatabaseClient(raw, DatabaseScope(request.user_id, None, DatabaseAccessKind.RUNTIME))
        worker = ScopedDatabaseClient(raw, DatabaseScope(request.user_id, None, DatabaseAccessKind.WORKER))
        executor = ToolExecutor(runtime, request.user_id, actor.conversation_id, task_id=actor.task_id,
                                image_execution_token=token, tool_entrypoint="model")
        dispatcher = ToolDispatcher({("legacy", "generate_image"): executor._generate_image})
        yield actor, prepared, request, ToolExecutionService(build_legacy_catalog(), dispatcher), runtime, worker
    finally:
        raw.pool.close()


async def test_three_images_revise_only_invalid_after_checkpoint(media, isolated_db, monkeypatch):
    actor, prepared, request, service, db, worker = media
    facts = dict(dsn=isolated_db, user=request.user_id)
    controls = ChatImageControls(db, request.user_id, None)
    lifecycle = ChatImageLifecycle(worker, get_settings())
    sent = []

    async def generate(**kwargs):
        sent.append(kwargs["prompt"])
        if kwargs["prompt"] == "森林":
            raise TimeoutError("provider response lost")
        return ImageGenerateResult(task_id=str(uuid4()), status=TaskStatus.PENDING)

    adapter = SimpleNamespace(generate=generate, close=AsyncMock())
    monkeypatch.setattr("services.adapters.factory.create_image_adapter", lambda *a, **kw: adapter)
    context = replace(prepared.execution_context, permission_mode="auto", check_input=window.input_guard(actor))
    args = [dict(mode="text_to_image", aspect_ratio="1:1", prompt=name) for name in ("湖泊", "山峰", "森林")]
    batch = [call("generate_image", args[0], "one"),
             call("generate_image", dict(args[1], resolution="8K"), "two"),
             call("generate_image", args[2], "three")]
    order = call_order(batch)
    results = []
    for raw in batch:
        result = await service.execute(ToolCall(raw["id"], raw["name"], json.loads(raw["arguments"])), context)
        results.append((raw, result, result.is_failure, result.display["text"]))
    with pytest.raises(ValueError, match="Unmatched tool receipt"):
        ordered_receipts(order, [*results[:2], (dict(batch[2], id=""), *results[2][1:])])
    results = ordered_receipts(order, reversed(results))
    first, bad, third = [row[1] for row in results]
    assert isinstance(bad.exception, ToolArgumentValidationError) and not bad.execution.handler_started
    assert any(issue["path"] == "$.resolution" for issue in bad.exception.issues)
    assert first.metadata["accepted"] and third.metadata["accepted"] and not sent
    prepared.messages.append(engine._assistant_tool_message("", batch))
    apply_tool_results(tool_results=results, messages=prepared.messages, content_blocks=[],
                       start_times={}, tool_context=prepared.tool_context)
    first_id, third_id = first.metadata["task_id"], third.metadata["task_id"]
    await lifecycle.submit(await controls.task(first_id))
    worker_rpc(facts, "record_chat_image_provider_result", first_id,
               Jsonb(dict(status="success", image_urls=["https://isolated.invalid/lake.png"])))
    assert publish(facts, first_id, status="completed")["outcome"] == "published"
    stale = await controls.task(third_id)
    await lifecycle.submit(stale)
    original = await controls.details(first_id)
    assert original["status"] == "completed"
    assert (await controls.details(third_id))["submission_state"] == "uncertain"
    event = change(actor, "只修正第二张并继续，第一张保留，第三张只查原单。")
    capture(actor, event)
    repair = ToolCall("two-fixed", "generate_image", args[1])
    with pytest.raises(TaskError, match="TASK_USER_INPUT_CHANGED"):
        await service.execute(repair, context)
    actor.push(ConversationCommand(command_id="pause", command_type=CommandType.PAUSE,
        task_id=actor.task_id, conversation_id=actor.conversation_id, turn_id=actor.turn_id))
    with pytest.raises(ConversationPauseRequested):
        await actor.safe_point(SafePoint.AFTER_TOOL, replay_payload=engine._build_replay_context(prepared.messages, [], 0))
    paused = actor.checkpoint_base["messages"]
    actor, prepared, _, request = await restored(actor, prepared, request)
    assert prepared.messages == paused
    await engine._inject_runtime_steers(actor, prepared)
    assert [m["tool_call_id"] for m in prepared.messages if m["role"] == "tool"] == ["one", "two", "three"]
    assert prepared.messages[-1]["content"] == event.message
    # Script the model consuming this event and selecting only the failed item.
    actor.task_direct_seen = (str(event.event_id),)
    fresh = replace(prepared.execution_context, permission_mode="auto", check_input=window.input_guard(actor))
    result = await service.execute(repair, fresh)
    second_id = result.metadata["task_id"]
    restarted = ChatImageLifecycle(worker, get_settings())
    await restarted.submit(await controls.task(second_id))
    await restarted.advance(await controls.task(third_id))
    await restarted.submit(stale)
    with pytest.raises(ValidationError, match="尚未完成"):
        await controls.replay(third_id, str(uuid4()))
    assert await controls.details(first_id) == original
    def check_submissions():
        assert sent == ["湖泊", "森林", "山峰"], "unexpected supplier submission"

    check_submissions()
    children = [await controls.details(i) for i in (first_id, second_id, third_id)]
    assert [c["submission_state"] for c in children] == ["published", "accepted", "uncertain"]
    assert [c["input"]["origin"]["tool_call_id"] for c in children] == ["one", "two-fixed", "three"]
    with psycopg.connect(isolated_db) as conn:
        assert conn.execute("SELECT count(*) FROM tasks WHERE user_id=%s AND type='image'", (request.user_id,)).fetchone() == (3,)
        billed = conn.execute("SELECT task_id::text FROM credit_transactions WHERE user_id=%s", (request.user_id,)).fetchall()
        assert sorted(x for x, in billed) == sorted([first_id, second_id, third_id])
        assert conn.execute("SELECT credits FROM users WHERE id=%s", (request.user_id,)).fetchone() == (
            100 - sum(c["input"]["estimated_credits"] for c in children),)

    # Simulate a worker incorrectly accepting both stale claims and send markers.
    # Its RPC double cannot alter the real ledger. The transport must detect the resend.
    with monkeypatch.context() as injected:
        rpc = AsyncMock(side_effect=[{"outcome": "claimed"}, {"outcome": "dispatch"}, {}])
        injected.setattr(restarted, "rpc", rpc)
        await restarted.submit(stale)
        with pytest.raises(AssertionError, match="unexpected supplier submission"):
            check_submissions()
        assert sent[-1] == "森林" and len(sent) == 4


@pytest.mark.parametrize("subject", ["电商笔记本主图", "湖畔音乐节海报"])
@pytest.mark.parametrize("mode", ["read", "draft", "generate", "missing", "fault", "fault_no_proof"])
async def test_draft_limit_before_native_dispatch(monkeypatch, subject, mode):
    from services.task_execution import content_objects as co, item_confirmation
    from tests.test_content_objects import ref
    from tests.test_model_directed_loop import execute
    from tests.test_request_action_limit import route
    from tests.test_saved_image_dispatch import native_resources
    from tests.semantic_fixtures import observed_revision

    text = subject + {"read": "，只读资料，不要存稿或生成。", "generate": "，保存后直接生成。"}.get(
        mode, "，只出稿，等我确认后再生成。")
    draft = dict(document=dict(items=[dict(title=subject, body=subject + "，暖光，米色背景。")]))
    if mode == "read":
        actor, prepared, handler, request, _ = await route(monkeypatch, text, "read")
        prepared.execution_context = replace(prepared.execution_context, action_limit=window.action_limit(actor, request))
        prepared.content_controls_available = True
        await execute(actor, prepared, handler, request, [call(co.SAVE, draft, "save"),
            call("generate_image", dict(mode="text_to_image", prompt=subject), "draw")])
        assert [m["tool_call_id"] for m in prepared.messages[-2:]] == ["save", "draw"]
        assert all("REQUEST_ACTION_RESTRICTED" in str(m["content"]) for m in prepared.messages[-2:])
        assert not co.catalog(actor.task_execution_state)
        handler._execute_tool_calls.assert_not_awaited()
        return
    actor, prepared, handler, request = setup(text)
    prepared.content_controls_available = True
    if mode != "generate":
        draft["confirmation"] = dict(tool="generate_image", wait_all=True)
    await execute(actor, prepared, handler, request, [call(co.SAVE, draft, "save")])
    saved, = co.catalog(actor.task_execution_state)
    observed_revision(actor, request, saved)
    handler._execute_tool_calls.assert_not_awaited()
    native_resources(actor)
    source = dict(content_source=ref(saved))
    if mode == "missing":
        source = dict(mode="text_to_image", prompt=subject)
    if mode in {"fault", "fault_no_proof"}:
        monkeypatch.setattr(item_confirmation, "check", lambda *a, **kw: None)
    if mode == "fault":
        # Isolate the item gate from the separate batch approval at dispatch.
        capture(actor, change(actor, "先别提交，等我确认。"))
        await engine._inject_runtime_steers(actor, prepared)
        actor.task_direct_seen = tuple(str(e.event_id) for e in actor.task_user_changes.items)
        proposal = item_confirmation.MediaDirective(tool="generate_image", approved=[1], confirmation_only=True)
        item_confirmation.record_decision(actor, request, actor.task_execution_state, proposal, proposed=True)
        assert actor.checkpoint_base["_media_decisions_v1"]["items"][-1]["proposed_items"] == [1]
        approval = AsyncMock(return_value=True)
        monkeypatch.setattr("services.task_execution.image_batch.request_confirmation", approval)

    async def dispatch(calls, *a, **kw):
        raw, = calls
        assert json.loads(raw["arguments"])["prompt"] == subject + "，暖光，米色背景。"
        receipt = AgentResult("已受理", metadata=dict(accepted=True, completed=False,
            task_id=str(uuid4()), message_id=str(uuid4()), submission_state="queued"))
        return [(raw, receipt, False, "已受理")]

    handler._execute_tool_calls.side_effect = dispatch
    await execute(actor, prepared, handler, request, [call("generate_image", source, "draw")])
    def check_no_generation():
        assert handler._execute_tool_calls.await_count == 0, "draft reached image dispatch"

    if mode == "fault":
        approval.assert_awaited_once()
        with pytest.raises(AssertionError, match="draft reached image dispatch"):
            check_no_generation()
    if mode in {"generate", "fault"}:
        handler._execute_tool_calls.assert_awaited_once()
    else:
        check_no_generation()
        reply = prepared.messages[-1]
        assert reply["role"] == "tool" and reply["tool_call_id"] == "draw"
        expected = {"draft": "等待用户确认", "missing": "确认必须绑定真实已保存条目",
                    "fault_no_proof": "本批图片未确认或内容已变化，未提交"}[mode]
        assert expected in reply["content"][0]["text"]
