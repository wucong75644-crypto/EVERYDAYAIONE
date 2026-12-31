"""04 acceptance: real Chat/ToolLoop/legacy entrypoints, mock business handlers only."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tests.tool_runtime_support import sampled_attempt
import pytest

from services.agent.agent_result import AgentResult
from services.agent.execution_budget import ExecutionBudget
from services.agent.loop_types import HookContext, LoopConfig, LoopStrategy
from services.agent.tool_loop_executor import ToolLoopExecutor
from services.handlers.chat_tool_mixin import ChatToolMixin
from services.tools import ToolCall
from services.tools.spec import thaw
from services.websocket_manager import WebSocketManager
from tests.tool_runtime_support import IdentityDB, MockHandlerExecutor


class ChatHarness(ChatToolMixin):
    def __init__(self, db=None, org_id="o1"):
        self.db = db or IdentityDB()
        self.org_id = org_id
        self.request_ctx = SimpleNamespace()
        self.execution_scope = None
        self._workspace_user_id = "u1"
        self._personal_context_allowed = True
        self._resource_manifest = None
        self._actor_enabled = False
        self._actor_invocation_store = None
        self._emit_tool_audit = Mock()
        self._push_tool_step_update = AsyncMock()
        self._pending_emit_payloads = []
        self._get_conv_source = Mock(return_value="web")


@pytest.fixture
def setup(monkeypatch, tmp_path):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'crawler_enabled', True)
    settings = get_settings()
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path))
    monkeypatch.setattr(settings, "file_workspace_enabled", True)
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "chat_image_async_enabled", True)
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: SimpleNamespace(
        bucket=SimpleNamespace(get_object_meta=Mock(return_value=SimpleNamespace(etag="mock-etag")))))
    manager = WebSocketManager()
    manager.send_to_task_or_user = AsyncMock()
    monkeypatch.setattr("services.handlers.chat_tool_mixin.ws_manager", manager)
    return manager, tmp_path


def existing_files(root, *names):
    """Execution now requires real targets even when the business handler is mocked."""
    for name in names:
        path = root / "org/o1/u1" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test")


def restore_records(executor):
    async def lookup(filename, *, record_id=None):
        key = record_id or filename
        return {"id": key, "relative_path": f"org/o1/u1/{key}.txt", "oss_object_key": f"mock/{key}"}
    executor._find_deleted_record = lookup


def loop_for(executor, *, names=None):
    loop = ToolLoopExecutor(adapter=Mock(), executor=executor, all_tools=[],
                            config=LoopConfig(max_turns=4, context_window=50000, tool_timeout=3),
                            strategy=LoopStrategy(force_tool_use_first=False), hooks=[])
    loop._emit_payloads = []
    # Direct batch tests and scripted _stream_one_turn doubles skip the gateway.
    # Real streaming clears this snapshot and consumes each actual response.
    if names is None:
        names = executor.allowed_tool_names
    ctx = HookContext(db=executor.db, user_id=executor.user_id, org_id=executor.org_id,
                      conversation_id=executor.conversation_id, task_id=None,
                      request_ctx=None, messages=[], tools_called=[], selected_tools=executor.tool_runtime.advertised(names))
    loop.consumed_attempt = sampled_attempt(ctx.selected_tools)
    return loop, ctx


def tc(name, args=None, call_id="call"):
    return {"id": call_id, "name": name, "arguments": json.dumps(args or {})}


async def invoke(entry, executor, calls, monkeypatch, harness=None, *, ecom_workflow_bound=False):
    executor.ecom_workflow_bound = ecom_workflow_bound
    if entry == "legacy":
        output = []
        for call in calls:
            try:
                output.append(await executor.execute(call["name"], json.loads(call["arguments"]), call_id=call["id"]))
            except Exception as error:
                output.append(error)
        return output
    if entry == "loop":
        loop, context = loop_for(executor, names=[c["name"] for c in calls])
        await loop._execute_tools(calls, context.selected_tools, "", context)
        return [m["content"] for m in context.messages if m["role"] == "tool"]
    harness = harness or ChatHarness(executor.db)
    harness.db = executor.db
    monkeypatch.setattr("services.tool_executor.ToolExecutor", lambda **_: executor)
    result = await harness._execute_tool_calls(calls, "task1", "c1", "m1", "u1", 1,
                                               permission_mode=executor.permission_mode,
                                               agent_domain=executor.agent_domain,
                                               ecom_workflow_bound=ecom_workflow_bound)
    return [r[1] for r in result]


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("name", ["file_search", "web_search"])
async def test_all_entrypoints_new_and_legacy_reach_dispatcher_once(setup, entry, name, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general")
    executor.handler.return_value = AgentResult(summary="原返回", status="success")
    dispatch = AsyncMock(wraps=executor.tool_runtime.service.dispatcher.dispatch)
    monkeypatch.setattr(executor.tool_runtime.service.dispatcher, "dispatch", dispatch)
    arguments = {"keyword": "x"} if name == "file_search" else {"query": "x"}
    output = await invoke(entry, executor, [tc(name, arguments)], monkeypatch)
    assert output and executor.handler.await_count == dispatch.await_count == 1


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("case", ["plan_write", "plan_generation", "query_write", "unknown_action", "domain",
                                  "foreign_user", "foreign_org", "foreign_path", "inactive", "unknown_tool"])
async def test_denial_precedes_handler_cache_and_ledger(setup, entry, case, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general")
    name, args = "web_search", {"query": "x"}
    if case == "plan_write": executor.permission_mode, name, args = "plan", "file_delete", {"files": ["test.txt"]}
    if case == "plan_generation": executor.permission_mode, name = "plan", "generate_image"
    if case == "query_write":
        from services.kuaimai.registry import TRADE_REGISTRY
        executor.agent_domain = "erp"
        name, args = "erp_trade_query", {"action": next(n for n, e in TRADE_REGISTRY.items() if e.is_write)}
    if case == "unknown_action": executor.agent_domain, name, args = "erp", "erp_trade_query", {"action": "not_an_action"}
    if case == "domain": name, args = "erp_trade_query", {"action": "list"}
    if case == "foreign_user": args["user_id"] = "other"
    if case == "foreign_org": args["org_id"] = "other"
    if case == "foreign_path": name, args = "file_search", {"path": "/other-user/private.txt"}
    if case == "inactive": executor.db.active = False
    if case == "unknown_tool": name = "unregistered_tool"
    cache = Mock()
    cache.get.side_effect = AssertionError("unauthorized cache access")
    lifecycle = Mock()
    lifecycle.replay = AsyncMock(side_effect=AssertionError("unauthorized replay"))
    lifecycle.begin = AsyncMock(side_effect=AssertionError("unauthorized invocation"))
    # Exercise the entrypoint and independently assert the same runtime's hooks.
    output = await invoke(entry, executor, [tc(name, args)], monkeypatch)
    result = await executor.tool_runtime.execute(name, args, call_id="hook-denial", cache=cache, lifecycle=lifecycle)
    assert output and result.execution.status == "not_started"
    assert result.execution.handler_started is False
    executor.handler.assert_not_awaited()
    cache.get.assert_not_called()
    lifecycle.replay.assert_not_awaited()
    lifecycle.begin.assert_not_awaited()


@pytest.mark.parametrize("is_admin", [True, False])
async def test_personal_skill_draft_is_available_to_members_and_admins(monkeypatch, is_admin):
    from core import config
    from services.tools import runtime_context

    settings = config.get_settings().model_copy(update={"skill_catalog_enabled": True, "skill_chat_creation_enabled": True})
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    identity_check = Mock(return_value=is_admin)
    monkeypatch.setattr(runtime_context, "_check_identity", identity_check)

    executor = MockHandlerExecutor(agent_domain="general")
    prepare = AsyncMock(return_value=AgentResult(summary="候选草稿", status="success"))
    executor._handlers["prepare_skill_draft"] = prepare

    result = await executor.tool_runtime.execute(
        "prepare_skill_draft",
        {"name": "商品图 Skill", "body": "参考图拆解并生成五条视角提示词。"},
        call_id="skill-draft",
    )

    identity_check.assert_called_once()
    assert result.execution.status == "succeeded"
    assert prepare.await_count == 1


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
@pytest.mark.parametrize("outcome", ["approved", "rejected", "timeout", "exception", "disconnect"])
async def test_real_confirmation_channel(setup, entry, outcome, monkeypatch):
    manager, root = setup
    path = root / "org/o1/u1/delete.txt"
    path.parent.mkdir(parents=True)
    path.write_text("fixture")
    harness = ChatHarness()
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = lambda call, ctx, decision: harness._confirm_tool_call(call, ctx, decision, "m1")
    sent = asyncio.Event()
    async def send(*args, org_id):
        message = args[-1]
        if message["type"] != "tool_confirm_request": return
        sent.set()
        if outcome == "disconnect": raise ConnectionError("closed")
        if outcome == "exception": raise RuntimeError("confirmation failed")
        request_id = message["payload"]["tool_call_id"]
        if outcome in {"approved", "rejected"}:
            assert manager.resolve_confirm(request_id, outcome == "approved", task_id="task1", conversation_id="c1", actor_user_id="u1", org_id=org_id)
    manager.send_to_task_or_user.side_effect = send
    if outcome == "timeout":
        original = manager.wait_for_confirm
        manager.wait_for_confirm = lambda call_id, **kw: original(call_id, **{**kw, "timeout": .01})
    output = await invoke(entry, executor, [tc("file_delete", {"files": ["delete.txt"]})], monkeypatch, harness)
    assert sent.is_set()
    assert executor.handler.await_count == (1 if outcome == "approved" else 0)
    assert path.read_text() == "fixture"  # only mock Handler; no real delete
    assert not manager._pending_confirms
    assert output


@pytest.mark.parametrize("change", ["permission_mode", "workspace_user_id", "org_id", "active", "allowed_tools"])
async def test_approval_cannot_survive_scope_or_authorization_change(setup, change):
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    async def approve(*_):
        if change == "permission_mode": executor.permission_mode = "plan"
        if change == "workspace_user_id": executor.workspace_user_id = "other"
        if change == "org_id": executor.org_id = "other"
        if change == "active": executor.db.active = False
        if change == "allowed_tools": executor.allowed_tool_names = frozenset()
        return True
    executor.tool_confirmer = approve
    result = await executor.tool_runtime.execute("file_delete", {"files": ["delete.txt"]}, call_id="same")
    assert not result.execution.handler_started
    executor.handler.assert_not_awaited()


async def test_changed_arguments_get_new_confirmation_and_duplicate_is_single_use(setup):
    existing_files(setup[1], "a.txt", "b.txt")
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = AsyncMock(return_value=True)
    runtime = executor.tool_runtime
    one = await runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")
    two = await runtime.execute("file_delete", {"files": ["b.txt"]}, call_id="same")
    duplicate = await runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")
    assert one.execution.handler_started and not two.execution.handler_started and not duplicate.execution.handler_started
    assert executor.handler.await_count == 1 and executor.tool_confirmer.await_count == 2
    bindings = [c.args[2].confirmation_binding for c in executor.tool_confirmer.call_args_list]
    assert bindings[0] != bindings[1]


@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_real_read_overlap_and_write_barriers(setup, entry, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general")
    policy = executor.tool_runtime.policy
    plan = Mock(wraps=policy.plan_batches)
    monkeypatch.setattr(policy, "plan_batches", plan)
    restore_records(executor)
    both = asyncio.Event()
    release = asyncio.Event()
    trace, running = [], set()
    async def handler(name, args):
        label = args.get("query") or args.get("keyword") or args.get("filename")
        trace.append(("start", label)); running.add(label)
        if label in {"A", "B"}:
            if {"A", "B"} <= running: both.set()
            await release.wait()
        elif label in {"C", "E"}:
            assert running == {label}
        elif label == "D":
            assert ("end", "C") in trace
        await asyncio.sleep(0)
        running.remove(label); trace.append(("end", label))
        return "ok"
    executor.handler.side_effect = handler
    calls = [tc("file_search", {"keyword": "A"}, "9"), tc("web_search", {"query": "B"}, "8"),
             tc("restore_file", {"filename": "C"}, "7"), tc("web_search", {"query": "D"}, "6"),
             tc("restore_file", {"filename": "E"}, "5")]
    task = asyncio.create_task(invoke(entry, executor, calls, monkeypatch))
    await asyncio.wait_for(both.wait(), 2)
    assert trace == [("start", "A"), ("start", "B")] or trace == [("start", "B"), ("start", "A")]
    release.set()
    await task
    plan.assert_called_once()
    assert trace.index(("start", "C")) > max(trace.index(("end", "A")), trace.index(("end", "B")))
    assert trace.index(("start", "D")) > trace.index(("end", "C"))
    assert trace.index(("start", "E")) > trace.index(("end", "D"))


@pytest.mark.parametrize("stage", ["before", "confirm", "handler"])
async def test_cancellation_propagates(setup, stage):
    existing_files(setup[1], "x.txt")
    event = asyncio.Event()
    executor = MockHandlerExecutor(agent_domain="general", cancellation_event=event, task_id="task1")
    started = asyncio.Event()
    async def blocked(*_):
        started.set()
        await asyncio.Event().wait()
    executor.handler.side_effect = blocked
    executor.tool_confirmer = blocked
    if stage == "before": event.set()
    task = asyncio.create_task(executor.tool_runtime.execute(
        "file_delete" if stage == "confirm" else "web_search", {"files": ["x.txt"]}, call_id="c"))
    if stage != "before":
        await asyncio.wait_for(started.wait(), 2)
        if stage == "confirm": event.set()
        else: task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert executor.handler.await_count == (1 if stage == "handler" else 0)


async def test_budget_exhausted_precedes_everything(setup):
    executor = MockHandlerExecutor(execution_budget=ExecutionBudget(max_wall_time=0))
    with pytest.raises(TimeoutError): await executor.execute("web_search", {"query": "x"})
    assert executor.db.reads == []
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("mode", ["scheduled", "preflight"])
@pytest.mark.parametrize("scope", ["valid", "empty", "missing", "unknown_version", "outside", "dangerous"])
async def test_scheduled_scope_intersection(setup, mode, scope, monkeypatch):
    name = "file_delete" if scope == "dangerous" else "web_search"
    allowed = {name} if scope != "outside" else {"file_search"}
    snapshot = {"version": 99 if scope == "unknown_version" else 1, "allowed_tools": sorted(allowed)}
    if scope == "missing": snapshot = {}
    if scope == "empty": allowed, snapshot = set(), {"version": 1, "allowed_tools": []}
    executor = MockHandlerExecutor(agent_domain="general", task_id="schedule", execution_mode=mode,
                                  allowed_tool_names=allowed, tool_policy_snapshot=snapshot)
    arguments = {"files": ["x"]} if scope == "dangerous" else {"query": "x"}
    await invoke("loop", executor, [tc(name, arguments)], monkeypatch)
    assert executor.handler.await_count == (1 if scope == "valid" else 0)


async def test_cache_cannot_survive_revoked_membership(setup):
    from services.agent.tool_result_cache import ToolResultCache
    cache = ToolResultCache()
    executor = MockHandlerExecutor(agent_domain="general")
    runtime = executor.tool_runtime
    args = {"query": "x"}
    first = await runtime.execute("social_crawler", args, call_id="a", cache=cache)
    cached = await runtime.execute("social_crawler", args, call_id="b", cache=cache)
    executor.db.active = False
    denied = await runtime.execute("social_crawler", args, call_id="c", cache=cache)
    assert first.execution.handler_started and cached.execution.cached
    assert denied.execution.status == "not_started"
    assert executor.handler.await_count == 1


async def test_real_tool_loop_run_uses_model_order(setup):
    executor = MockHandlerExecutor(agent_domain="general")
    restore_records(executor)
    loop, ctx = loop_for(executor)
    loop.consumed_attempt = sampled_attempt(executor.tool_runtime.advertised(["web_search", "restore_file"]))
    loop._stream_one_turn = AsyncMock(side_effect=[
        ({0: tc("web_search", {"query": "first"}, "z"), 1: tc("restore_file", {"filename": "next"}, "a")}, "", 3, 2, 1),
        ({}, "完成", 3, 2, 1),
    ])
    result = await loop.run([], executor.tool_runtime.advertised(), [], ctx, ExecutionBudget(max_turns=5))
    assert result.is_llm_synthesis and result.text == "完成"
    assert [call.args[0] for call in executor.handler.call_args_list] == ["web_search", "restore_file"]


@pytest.mark.parametrize("actor", [False, True])
@pytest.mark.parametrize("mode", ["auto", "plan"])
async def test_shared_chat_engine_passes_mode_and_retains_safe_points(setup, monkeypatch, actor, mode):
    from services.handlers.chat.execution_engine import _run_loop, ChatExecutionRequest
    from services.handlers.chat.stream_session import StreamTotals
    from services.handlers.permission_mode import PermissionMode
    from services.handlers.tool_loop_context import ToolLoopContext
    from services.tools.runtime_context import chat_context
    harness = ChatHarness()
    created = []
    def factory(**kw):
        from services.agent.tool_executor import ToolExecutor
        exe = ToolExecutor(**kw)
        exe._handlers["web_search"] = AsyncMock(return_value="read")
        exe._handlers["generate_image"] = AsyncMock(return_value="image")
        created.append(exe)
        return exe
    monkeypatch.setattr("services.tool_executor.ToolExecutor", factory)
    event, budget = asyncio.Event(), ExecutionBudget(max_turns=5)
    context = chat_context(harness, user_id="u1", conversation_id="c1", task_id="task1",
                           permission_mode=mode, budget=budget, cancellation=event)
    prepared = SimpleNamespace(budget=budget, permission=PermissionMode(mode=mode), core_tools=[],
                               execution_context=context, tool_context=ToolLoopContext(org_id="o1", agent_domain="general"), messages=[])
    calls = [tc("web_search", {"query": "x"}, "a"), tc("generate_image", {"mode": "text_to_image", "prompt": "x"}, "b")]
    monkeypatch.setattr("services.handlers.chat.execution_engine._read_turn", AsyncMock(side_effect=[
        ("", "", calls, set()), ("结束", "", [], set()),
    ]))
    runtime = None
    if actor:
        from services.conversation_turn_runtime import ConversationTurnRuntime
        runtime = ConversationTurnRuntime(conversation_id='c1',task_id='task1',turn_id='turn',
            cancellation_event=event,execution_token='lease')
        runtime.safe_point = AsyncMock()
    sink = AsyncMock()
    sink.emit_empty_thinking = False
    await _run_loop(handler=harness, request=ChatExecutionRequest(
        content=[], user_id="u1", conversation_id="c1", task_id="task1", message_id="m1",
        model_id="mock", context_anchor=None, permission_mode=mode,
    ), prepared=prepared, cancellation_event=event, sink=sink, totals=StreamTotals(), blocks=[], runtime=runtime)
    assert len(created) == 1
    assert prepared.execution_context.authorized_tool_names is None
    exe = created[0]
    assert exe.permission_mode == mode and exe.agent_domain == "general"
    assert exe.execution_budget is budget and exe.cancellation_event is event
    assert exe._handlers["web_search"].await_count == 1
    assert exe._handlers["generate_image"].await_count == (1 if mode == "auto" else 0)
    if actor:
        from services.conversation_commands import SafePoint
        points = [c.args[0] for c in runtime.safe_point.call_args_list]
        assert SafePoint.BEFORE_TOOL in points and SafePoint.AFTER_TOOL in points


def test_chat_context_keeps_working_when_mcp_is_enabled(monkeypatch):
    from core.config import get_settings
    from services.tools.runtime_context import chat_context

    monkeypatch.setattr(get_settings(), "mcp_connectors_enabled", True)
    monkeypatch.setattr("services.tools.mcp_org.connector_is_enabled", lambda *args, **kwargs: True)
    context = chat_context(
        ChatHarness(), user_id="u1", conversation_id="c1", task_id="task1",
        permission_mode="auto",
    )

    assert context.feature_flags["mcp_connectors_enabled"] is True
    assert context.feature_flags["mcp_connector_test_readonly_enabled"] is True


def test_chat_context_fails_closed_for_mcp_without_database(monkeypatch):
    from core.config import get_settings
    from services.tools.runtime_context import chat_context

    monkeypatch.setattr(get_settings(), "mcp_connectors_enabled", True)
    connector_check = Mock(side_effect=AssertionError("database is required"))
    monkeypatch.setattr("services.tools.mcp_org.connector_is_enabled", connector_check)
    handler = ChatHarness()
    del handler.db

    context = chat_context(
        handler, user_id="u1", conversation_id="c1", task_id="task1",
        permission_mode="auto",
    )

    assert context.feature_flags["mcp_connectors_enabled"] is True
    assert context.feature_flags["mcp_connector_test_readonly_enabled"] is False
    connector_check.assert_not_called()


async def test_channel_actor_owner_and_personal_tool_isolation(setup, monkeypatch):
    from services.handlers.chat.execution_scope import ExecutionScope
    scope = ExecutionScope("u1", "channel", "channel-owner", False, "chat-id")
    executor = MockHandlerExecutor(agent_domain="general", workspace_user_id="channel-owner",
                                  context_scope="channel", personal_context_allowed=False,
                                  execution_scope=scope, channel_scope_id="chat-id")
    executor.db.conversation.update(user_id=None, scope_type="channel", scope_id="chat-id", source="wecom")
    await invoke("loop", executor, [tc("file_search", {}), tc("manage_scheduled_task", {"action": "list"}, "personal")], monkeypatch)
    assert [c.args[0] for c in executor.handler.call_args_list] == ["file_search"]
    context = executor.tool_runtime.context()
    assert context.actor_user_id == "u1" and context.workspace_owner_id == "channel-owner"
    assert "manage_scheduled_task" not in {t["function"]["name"] for t in executor.tool_runtime.advertised()}
    executor.db.conversation["scope_id"] = "other-group"
    result = await executor.tool_runtime.execute("file_search", {}, call_id="other-group")
    assert not result.execution.handler_started
    assert executor.handler.await_count == 1


class InvocationStore:
    def __init__(self, row=None, begin="execute"):
        self.row = row
        self.begin_outcome = begin
        self.trace = []
        self.completed = []
    def lookup(self, **kw): self.trace.append("lookup"); return self.row
    def mark_stale(self, **kw): self.trace.append("mark_stale"); return {}
    def begin(self, **kw): self.trace.append("begin"); return {"outcome": self.begin_outcome}
    def complete(self, **kw): self.trace.append("complete"); self.completed.append(kw); return {}


def actor_harness(store):
    h = ChatHarness()
    h._actor_enabled, h._actor_turn_id, h._actor_execution_token = True, "turn", "lease"
    h._actor_invocation_store = store
    return h


@pytest.mark.parametrize("outcome", ["execute", "in_progress", "uncertain", "ownership_lost"])
async def test_invocation_gate_and_legacy_completion(setup, monkeypatch, outcome):
    store = InvocationStore(begin=outcome)
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    raw = AgentResult(summary="业务失败", status="error", error_message="business_error")
    executor.handler.return_value = raw
    output = await invoke("chat", executor, [tc("generate_image", {"prompt": "x"})], monkeypatch, harness)
    assert executor.handler.await_count == (1 if outcome == "execute" else 0)
    assert store.trace[:3] == ["lookup", "mark_stale", "begin"]
    if outcome == "execute":
        assert store.completed[0]["status"] == "succeeded"
        assert store.completed[0]["result"]["kind"] == "agent_result"
        assert store.completed[0]["result"]["status"] == "error"
        assert output[0].raw is raw
    else: assert store.completed == []


@pytest.mark.parametrize("failure", ["handler", "delivery", "completion"])
async def test_handler_uncertain_is_separate_from_delivery_failure(setup, monkeypatch, failure):
    store = InvocationStore()
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    if failure == "handler": executor.handler.side_effect = RuntimeError("external error")
    if failure == "delivery": monkeypatch.setattr("services.handlers.chat_tool_result_mixin.ChatToolResultMixin._process_tool_result", AsyncMock(side_effect=ConnectionError("delivery")))
    if failure == "completion": store.complete = Mock(side_effect=RuntimeError("DB unavailable"))
    try: await invoke("chat", executor, [tc("generate_image", {"prompt": "x"})], monkeypatch, harness)
    except ConnectionError: assert failure == "delivery"
    assert executor.handler.await_count == 1
    if failure != "completion": assert store.completed[0]["status"] == ("uncertain" if failure == "handler" else "succeeded")


async def test_replay_current_permissions_without_business_or_confirmation(setup, monkeypatch):
    from services.tool_invocation_store import hash_tool_arguments
    args = {"prompt": "x"}
    store = InvocationStore(row={"tool_name": "generate_image", "args_hash": hash_tool_arguments(args),
                                 "status": "succeeded", "result": {"kind": "scalar", "value": "原回放"}})
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    output = await invoke("chat", executor, [tc("generate_image", args)], monkeypatch, harness)
    assert [r.model_content("chat") for r in output] == ["原回放"] and store.trace == ["lookup"]
    executor.db.active = False
    await invoke("chat", executor, [tc("generate_image", args, "revoked")], monkeypatch, harness)
    assert store.trace == ["lookup"]
    executor.handler.assert_not_awaited()
    assert store.completed == []


async def test_actor_durable_approval_bound_to_arguments_and_owner(setup, monkeypatch):
    from dataclasses import asdict, replace
    from services.tools.file_calls import resolve_file_call
    existing_files(setup[1], "a.txt", "b.txt")
    from services.tools.policy import _digest
    from services.tools.runtime_context import refresh_context, resolve_resources
    from services import tool_confirmation_receipts as receipts
    manager, _ = setup
    store = InvocationStore()
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = lambda call, ctx, decision: harness._confirm_tool_call(call, ctx, decision, "m1")
    runtime = executor.tool_runtime
    args = {"files": ["a.txt"]}
    context = await refresh_context(executor, runtime.context("call"), runtime.registry)
    prepared = resolve_file_call(executor, "file_delete", args)
    await prepared.prepare()
    context = replace(context, resource_versions=prepared.binding)
    decision = runtime.policy.decide("file_delete", context, prepared.arguments)
    digest = _digest(asdict(decision.confirmation_binding))
    ticket = dict(tool_call_id="approval2:resumed", expires_at="2099-01-01T00:00:00+00:00")
    issue, consume, close = Mock(return_value=ticket), Mock(return_value=True), Mock()
    monkeypatch.setattr(receipts, "issue_confirmation", issue)
    monkeypatch.setattr(receipts, "consume_confirmation", consume)
    monkeypatch.setattr(receipts, "close_confirmation", close)
    await invoke("chat", executor, [tc("file_delete", args)], monkeypatch, harness)
    executor.handler.assert_awaited_once()
    requests = [c for c in manager.send_to_task_or_user.call_args_list if c.args[-1]["type"] == "tool_confirm_request"]
    assert requests == []  # pending durable approval resumes without another dialog
    assert store.completed[0]["status"] == "succeeded"
    other_args = resolve_resources(executor, "file_delete", {"files": ["b.txt"]})
    changed = runtime.policy.decide("file_delete", context, other_args)
    assert _digest(asdict(changed.confirmation_binding)) != digest
    owner = dict(user_id="u1", org_id="o1", conversation_id="c1", task_id="task1",
                 execution_token="lease")
    assert issue.call_args.kwargs["binding_digest"] == digest
    consume.assert_called_once_with(**owner, tool_call_id=ticket["tool_call_id"], binding_digest=digest)
    close.assert_called_once_with(**owner, tool_call_id=ticket["tool_call_id"])
    assert not manager._pending_confirms


@pytest.mark.parametrize("name,args", [("manage_scheduled_task", {"action": "pause", "task_id": "business-task"}),
                                      ("code_execute", {"code": "print(1)"})])
async def test_proposals_and_resource_notices_do_not_add_confirmation(setup, name, args):
    executor = MockHandlerExecutor(agent_domain="general", permission_mode="plan", task_id="task1")
    executor.tool_confirmer = AsyncMock(side_effect=AssertionError("duplicate confirmation"))
    await executor.execute(name, args)
    executor.handler.assert_awaited_once()
    executor.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("mode", ["production", "preflight"])
async def test_scheduled_agent_real_assembly_and_loop(setup, monkeypatch, mode):
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.agent.tool_executor import ToolExecutor
    from tests.test_scheduled_task_agent_integration import FakeAdapter
    from services.agent.loop_hooks import ToolAuditHook
    adapter = FakeAdapter([
        {"tool_calls": [{"id": "a", "name": "web_search", "args": '{"query":"x"}'}]},
        {"text": "已完成只读查询"},
    ])
    monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: SimpleNamespace(open_chat=lambda _: adapter))
    handler = AsyncMock(return_value=AgentResult(summary="只读数据"))
    monkeypatch.setattr(ToolExecutor, "_web_search", handler)
    monkeypatch.setattr(ToolAuditHook, "on_tool_end", AsyncMock())
    task = {"id": "scheduled", "user_id": "u1", "org_id": "o1", "prompt": "读取", "timeout_sec": 60,
            "execution_policy": {"version": 1, "allowed_tools": ["web_search"], "required_tools": ["web_search"]}}
    result = await ScheduledTaskAgent(IdentityDB(), task, execution_mode=mode).execute()
    assert result.status == "success" and result.text == "已完成只读查询"
    handler.assert_awaited_once_with({"query": "x"})
    assert adapter.closed


async def test_manifest_revocation_after_confirmation_precedes_invocation(setup, monkeypatch):
    from services.handlers.resource_manifest import ResourceManifest, ResourceAsset
    manifest = ResourceManifest("task1", "input", (ResourceAsset("id", "x", "x.txt", "text/plain", 1, ""),), "fixture")
    store, harness = InvocationStore(), ChatHarness()
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1", resource_manifest=manifest)
    executor.resource_manifest_loader = AsyncMock(return_value=manifest)
    async def approve(*_):
        executor.resource_manifest_loader.side_effect = RuntimeError("RESOURCE_MANIFEST_SCOPE_MISMATCH")
        return True
    executor.tool_confirmer = approve
    from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
    harness = actor_harness(store)
    result = await executor.tool_runtime.execute("file_delete", {"files": ["x.txt"]}, call_id="c",
                                                 lifecycle=ActorToolLifecycle(harness, executor.tool_runtime.context("c")))
    assert not result.execution.handler_started
    assert store.trace == ["lookup"] and store.completed == []
    executor.handler.assert_not_awaited()


async def test_business_permission_checker_denies_before_handler(setup, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general")
    runtime = executor.tool_runtime
    spec = runtime.registry.require("web_search")
    runtime.registry._specs["web_search"] = replace(spec, policy_rules=replace(spec.policy_rules, required_permissions=("task.view",)))
    executor.tool_policy_snapshot = {"permissions": {"task.view": True}}
    checker = AsyncMock(return_value=frozenset())
    monkeypatch.setattr("services.permissions.checker.PermissionChecker.check_many", checker)
    result = await runtime.execute("web_search", {"query": "x"}, call_id="permission")
    assert result.execution.status == "not_started"
    checker.assert_awaited_once_with("u1", "o1", {"task.view"})
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("entry", ["legacy", "chat", "loop"])
async def test_feature_disabled_is_not_a_handler_call(setup, monkeypatch, entry):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", False)
    executor = MockHandlerExecutor(agent_domain="general")
    await invoke(entry, executor, [tc("file_search")], monkeypatch)
    assert "file_search" not in {t["function"]["name"] for t in executor.tool_runtime.advertised()}
    executor.handler.assert_not_awaited()


async def test_legacy_snapshot_is_still_an_upper_bound_in_interactive_mode(setup):
    executor = MockHandlerExecutor(agent_domain="general", tool_policy_snapshot={"allowed_tools": ["file_search"]})
    with pytest.raises(PermissionError, match="outside_execution_authorization"):
        await executor.execute("web_search", {"query": "x"})
    executor.handler.assert_not_awaited()


async def test_restored_file_id_uses_manifest_and_preserves_legacy_replay(setup, monkeypatch):
    from services.handlers.resource_manifest import ResourceManifest, ResourceAsset
    from services.agent.file_id import compute_fid
    from services.tool_invocation_store import hash_tool_arguments
    manager, root = setup
    path = str(root / "org/o1/u1/restored.txt")
    manifest = ResourceManifest("task1", "input", (ResourceAsset("asset", "restored.txt", "restored.txt", "text/plain", 1, ""),), "fixture")
    store = InvocationStore(row={"tool_name": "file_delete", "args_hash": hash_tool_arguments({"files": [path]}),
                                 "status": "succeeded", "result": {"kind": "scalar", "value": "已删除"}})
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1", resource_manifest=manifest)
    executor.tool_confirmer = AsyncMock(side_effect=AssertionError("replay must not ask again"))
    output = await invoke("chat", executor, [tc("file_delete", {"file_ids": [compute_fid("o1", "restored.txt")]})], monkeypatch, harness)
    assert [r.model_content("chat") for r in output] == ["已删除"] and store.trace == ["lookup"]
    assert not (root / "org").exists()
    executor.handler.assert_not_awaited()
    executor.tool_confirmer.assert_not_awaited()


async def test_restore_record_with_foreign_destination_is_rejected_before_handler(setup):
    executor = MockHandlerExecutor(agent_domain="general")
    executor._find_deleted_record = AsyncMock(return_value={"relative_path": "org/o1/other/private.txt"})
    result = await executor.tool_runtime.execute("restore_file", {"filename": "private.txt"})
    assert not result.execution.handler_started
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("entry", ["legacy", "loop"])
@pytest.mark.parametrize("kind", ["read", "write", "query_write", "unknown_category"])
async def test_real_erp_action_route(setup, monkeypatch, entry, kind):
    from services.kuaimai.registry import TRADE_REGISTRY
    executor = MockHandlerExecutor(agent_domain="erp", task_id="task1")
    executor.tool_confirmer = AsyncMock(return_value=True)
    action = next(name for name, rule in TRADE_REGISTRY.items() if rule.is_write == (kind != "read"))
    name = "erp_trade_query" if kind in {"read", "query_write"} else "erp_execute"
    args = {"action": action, "params": {}}
    if name == "erp_execute":
        args["category"] = "not_known" if kind == "unknown_category" else "trade"
    await invoke(entry, executor, [tc(name, args)], monkeypatch)
    assert executor.handler.await_count == (1 if kind in {"read", "write"} else 0)
    assert executor.tool_confirmer.await_count == (1 if kind == "write" else 0)


@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_batch_cancellation_stops_sibling_reads_and_skips_write(setup, monkeypatch, entry):
    executor = MockHandlerExecutor(agent_domain="general")
    both, cancel = asyncio.Event(), asyncio.Event()
    active, finished = set(), set()
    async def run(name, args):
        active.add(name)
        if len(active) == 2: both.set()
        try:
            await cancel.wait()
            if name == "file_search": raise asyncio.CancelledError()
            await asyncio.Event().wait()
        finally: finished.add(name)
    executor.handler.side_effect = run
    task = asyncio.create_task(invoke(entry, executor, [tc("file_search", {}, "a"), tc("web_search", {"query": "x"}, "b"), tc("restore_file", {"filename": "c"}, "c")], monkeypatch))
    await asyncio.wait_for(both.wait(), 2)
    cancel.set()
    with pytest.raises(asyncio.CancelledError): await task
    assert finished == {"file_search", "web_search"}
    assert executor.handler.await_count == 2


async def test_replay_foreign_artifact_denied_without_business(setup, monkeypatch):
    from services.tool_invocation_store import hash_tool_arguments
    args = {"prompt": "x"}
    store = InvocationStore(row={"tool_name": "generate_image", "args_hash": hash_tool_arguments(args), "status": "succeeded",
                                 "result": {"kind": "agent_result", "summary": "hidden", "status": "success",
                                            "emit_payloads": [{"kind": "file", "workspace_path": "/other-user/private.txt"}]}})
    harness = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    output = await invoke("chat", executor, [tc("generate_image", args)], monkeypatch, harness)
    assert "replay_resource_scope_mismatch" in output[0].model_content("chat")
    assert "hidden" not in output[0].model_content("chat")
    executor.handler.assert_not_awaited()
    assert store.trace == ["lookup"] and store.completed == []


async def test_chat_reuses_request_service_across_model_rounds(setup, monkeypatch):
    from services.agent.tool_executor import ToolExecutor
    harness = ChatHarness()
    created = []
    handler = AsyncMock(return_value="one")
    def factory(**kw):
        executor = ToolExecutor(**kw)
        executor._handlers["generate_image"] = handler
        created.append(executor)
        return executor
    monkeypatch.setattr("services.tool_executor.ToolExecutor", factory)
    for turn in [1, 2]:
        await harness._execute_tool_calls([tc("generate_image", {"mode": "text_to_image", "prompt": "x"})], "task1", "c1", "m1", "u1", turn)
    assert len(created) == 1
    handler.assert_awaited_once()


async def test_scheduled_revocation_precedes_template_copy(setup, monkeypatch):
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    database = IdentityDB()
    database.active = False
    adapter = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: SimpleNamespace(open_chat=lambda _: adapter))
    task = {"id": "scheduled", "user_id": "u1", "org_id": "o1", "prompt": "读取", "timeout_sec": 60,
            "execution_policy": {"version": 1, "allowed_tools": ["web_search"]}}
    agent = ScheduledTaskAgent(database, task)
    agent._prepare_template = AsyncMock()
    result = await agent.execute()
    assert result.status == "error" and result.error_message == "identity_or_authorization_unavailable"
    agent._prepare_template.assert_not_awaited()


async def test_declared_permission_is_loaded_without_trusting_a_prior_boolean(setup, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general")
    runtime = executor.tool_runtime
    spec = runtime.registry.require("web_search")
    runtime.registry._specs["web_search"] = replace(spec, policy_rules=replace(spec.policy_rules, required_permissions=("task.view",)))
    monkeypatch.setattr("services.permissions.checker.PermissionChecker.check_many", AsyncMock(return_value=frozenset({"task.view"})))
    result = await runtime.execute("web_search", {"query": "x"}, call_id="granted")
    assert result.execution.handler_started
    executor.handler.assert_awaited_once()


async def test_cache_write_failure_preserves_completed_business_and_single_use(setup):
    executor = MockHandlerExecutor(agent_domain="general")
    cache = Mock(get=Mock(return_value=None), put=Mock(side_effect=RuntimeError("cache unavailable")))
    result = await executor.tool_runtime.execute("social_crawler", {"query": "x"}, call_id="cached", cache=cache)
    assert result.execution.status == "succeeded" and result.execution.handler_started
    duplicate = await executor.tool_runtime.execute("social_crawler", {"query": "x"}, call_id="cached", cache=cache)
    assert duplicate.execution.status == "not_started"
    executor.handler.assert_awaited_once()
    cache.put.assert_called_once()


@pytest.mark.parametrize("fail_first", [False, True])
async def test_chat_images_prepare_concurrently_and_publish_in_plan_order(setup, monkeypatch, fail_first):
    harness = ChatHarness()
    prepared, published = [], []
    all_started = asyncio.Event()

    async def execute(call, executor, *unused):
        prepared.append(call["id"])
        if len(prepared) == 3:
            all_started.set()
        # A serial dispatcher cannot pass this barrier.
        await asyncio.wait_for(all_started.wait(), timeout=1)
        if fail_first and call["id"] == "0":
            return call, "rejected", True, "error"
        previous, _ = executor._image_acceptance_order[call["id"]]
        if previous is not None:
            await asyncio.wait_for(previous.wait(), timeout=1)
        published.append(call["id"])
        return call, "accepted", False, ""

    monkeypatch.setattr(harness, "_execute_single_tool", execute)
    calls = [tc("generate_image", {"mode": "text_to_image", "prompt": str(i)}, str(i)) for i in range(3)]
    results = await harness._execute_tool_calls(calls, "task1", "c1", "m1", "u1", 1)
    assert prepared == ["0", "1", "2"]
    assert published == (["1", "2"] if fail_first else ["0", "1", "2"])
    assert [result[0]["id"] for result in results] == ["0", "1", "2"]


async def test_actor_skill_candidate_result_does_not_enter_mcp_checkpoint(setup, monkeypatch):
    from core import config
    settings = config.get_settings().model_copy(update={
        "skill_catalog_enabled": True, "skill_chat_creation_enabled": True})
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    prepare = AsyncMock(return_value=AgentResult(summary="候选已生成", status="success"))
    executor._handlers["prepare_skill_draft"] = prepare
    from tests.test_mcp_connector import actor_harness, InvocationStore
    harness = actor_harness(InvocationStore())
    harness._actor_runtime = SimpleNamespace(
        task_id='task1', conversation_id='c1', turn_id='turn', mcp_invocations={})
    output = await invoke('chat', executor, [tc('prepare_skill_draft',
        {'name': '持续任务方法', 'description': '只读观察', 'body': '读取真实数据'}, 'skill-id')],
        monkeypatch, harness)
    assert output[0].status == 'success', repr(output[0])
    assert prepare.await_count == 1
    assert harness._actor_runtime.mcp_invocations == {}


async def test_current_search_missing_manifest_stops_before_dispatch(setup, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor.tool_confirmer = AsyncMock(return_value=True)
    result, = await invoke("chat", executor, [tc("file_search", {"scope": "current"})], monkeypatch)
    assert "RESOURCE_SCOPE_UNAVAILABLE" in result.model_content("chat")
    executor.handler.assert_not_awaited()
    executor.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("entry", ["chat", "loop"])
@pytest.mark.parametrize(("tool", "raw", "issue_path"), [
    ("web_search", '{"query":"x","query":"y"}', "$"),
    ("web_search", '[]', "$"),
    ("web_search", '{"query":"x","extra":1}', "$.extra"),
    ("web_search", '{"query":" "}', "$.query"),
    ("file_search", '{"scope":"current","file_filter":"*.xlsx"}', "$.file_filter"),
    ("file_search", "[]", "$"),
    ("file_search", '{"scope":"current","scope":"workspace"}', "$"),
    ("file_delete", '{"files":["test.txt"],"keep_backup":false}', "$.keep_backup"),
    ("manage_scheduled_task", '{"action":"create","definition":{"notification_policy":{"threshold":"15"}}}',
     "$.definition.notification_policy.threshold"),
    ("erp_trade_query", '{"action":"list","params":{"shop_id":4},"platform":"taobao"}', "$.platform"),
])
async def test_reviewed_model_arguments_fail_without_dispatch(setup, entry, tool, raw, issue_path, monkeypatch):
    _, root = setup
    existing_files(root, "test.txt")
    # Explicit current scope needs a trusted manifest before argument validation.
    # A present, empty manifest grants no access to previously uploaded files.
    manifest = None
    if tool == "file_search" and issue_path == "$.file_filter":
        from services.handlers.resource_manifest import ResourceManifest
        manifest = ResourceManifest("task1", "m1", (), "input")
    executor = MockHandlerExecutor(
        agent_domain="erp" if tool.startswith("erp_") else "general", tool_entrypoint="model",
        resource_manifest=manifest)
    executor.tool_confirmer = AsyncMock(return_value=True)
    if tool == "erp_trade_query":
        from services.kuaimai.registry import TRADE_REGISTRY

        arguments = json.loads(raw)
        arguments["action"] = next(name for name, rule in TRADE_REGISTRY.items() if not rule.is_write)
        raw = json.dumps(arguments)
    call = {"id": "invalid", "name": tool, "arguments": raw}
    result, = await invoke(entry, executor, [call], monkeypatch)

    content = result if isinstance(result, str) else result.model_content("chat")
    assert "MODEL_TOOL_ARGUMENTS_INVALID" in content
    assert issue_path in content
    executor.handler.assert_not_awaited()
    executor.tool_confirmer.assert_not_awaited()


@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_erp_model_contract_preserves_action_params(setup, entry, monkeypatch):
    from services.kuaimai.registry import TRADE_REGISTRY

    executor = MockHandlerExecutor(agent_domain="erp", tool_entrypoint="model")
    action = next(name for name, rule in TRADE_REGISTRY.items() if not rule.is_write)
    arguments = {"action": action, "params": {"shop_id": 3, "start_date": "2026-11-01"}, "page": 2}
    await invoke(entry, executor, [tc("erp_trade_query", arguments)], monkeypatch)
    executor.handler.assert_awaited_once_with("erp_trade_query", arguments)


async def test_recorded_result_replays_before_new_model_contract(setup):
    from services.tools import ToolResult

    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    runtime = executor.tool_runtime
    legacy = {"query": "完整搜索条件", "legacy_hint": "原调用保留"}
    context = runtime.context("old")
    call = ToolCall("old", "web_search", legacy)
    receipt = ToolResult.wrap("原结果", call=call, context=context, decision=runtime.policy.decide(call.name, context, call.arguments))
    lifecycle = Mock()
    lifecycle.replay = AsyncMock(return_value=receipt)
    lifecycle.begin = AsyncMock(side_effect=AssertionError("replay must not reserve a new invocation"))
    replay = await runtime.execute(call.name, legacy, call_id=call.call_id, lifecycle=lifecycle)
    assert replay is receipt
    assert thaw(lifecycle.replay.await_args.args[0].arguments) == legacy
    lifecycle.begin.assert_not_awaited()
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_erp_model_contract_accepts_legacy_query_without_changing_arguments(setup, entry, monkeypatch):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    arguments = {"query": "查询上周订单，按店铺分组"}
    await invoke(entry, executor, [tc("erp_agent", arguments)], monkeypatch)
    executor.handler.assert_awaited_once_with("erp_agent", arguments)


@pytest.mark.parametrize("entry", ["chat", "loop"])
@pytest.mark.parametrize("patch,path", [
    ({"extra": "private-value"}, "$.extra"), ({"platform": "unknown"}, "$.platform"),
    ({"crawl_type": "other"}, "$.crawl_type"), ({"keywords": " ,\t,"}, "$.keywords"),
    ({"max_results": 0}, "$.max_results"), ({"max_results": -1}, "$.max_results"),
    ({"max_results": 31}, "$.max_results"), ({"max_results": "10"}, "$.max_results"),
    ({"max_results": True}, "$.max_results"), ({"keywords": None}, "$.keywords"),
])
async def test_social_repair_before_dispatch(setup, monkeypatch, entry, patch, path):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    args = dict(platform="dy", keywords="春季, 文具", crawl_type="detail", max_results=30)
    invalid = {**args, **patch}
    if invalid["keywords"] is None:
        del invalid["keywords"]
    result, = await invoke(entry, executor, [tc("social_crawler", invalid, "bad")], monkeypatch)
    content = result if isinstance(result, str) else result.model_content("chat")
    assert "MODEL_TOOL_ARGUMENTS_INVALID" in content and path in content
    assert "not_dispatched" in content and "repair_arguments" in content
    assert "allowed_fields" in content and "private-value" not in content
    executor.handler.assert_not_awaited()
    await invoke(entry, executor, [tc("social_crawler", args, "fixed")], monkeypatch)
    executor.handler.assert_awaited_once_with("social_crawler", args)


async def test_social_repair_does_not_restore_permission(setup):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    args = dict(platform="xhs", keywords="文具")
    bad = await executor.tool_runtime.execute("social_crawler", dict(args, extra=True), call_id="bad")
    assert "MODEL_TOOL_ARGUMENTS_INVALID" in bad.model_content("chat")
    executor.db.active = False
    denied = await executor.tool_runtime.execute("social_crawler", args, call_id="fixed")
    assert denied.execution.status == "not_started"
    assert "MODEL_TOOL_ARGUMENTS_INVALID" not in denied.model_content("chat")
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("options,count,mode", [({}, 10, "search"), ({"max_results": 30, "crawl_type": "detail"}, 30, "detail")])
async def test_social_service_boundary(setup, monkeypatch, options, count, mode):
    from services.agent.crawler_tool_mixin import CrawlerToolMixin
    service = Mock()
    from services.crawler.models import CrawlPreview, CrawlResult
    service.execute = AsyncMock(return_value=CrawlResult("wb"))
    service.format_preview.return_value = CrawlPreview("未找到相关内容", 0, False)
    monkeypatch.setattr("services.crawler.service.CrawlerService", lambda: service)
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor._handlers["social_crawler"] = CrawlerToolMixin()._social_crawler
    result = await executor.tool_runtime.execute("social_crawler", dict(platform="wb", keywords="春季, 文具", **options), call_id="ok")
    assert result.status == "empty" and result.metadata["total_found"] == 0
    service.execute.assert_awaited_once_with(platform="wb", keywords=["春季", "文具"], max_notes=count, crawl_type=mode)


@pytest.mark.parametrize("entry", ["loop", "chat"])
@pytest.mark.parametrize("patch", [{"unknown_filter": "opaque-arg"}, {"max_results": "3"}])
async def test_reach_arguments_are_not_cleaned_before_policy(setup, monkeypatch, entry, patch):
    from core.config import get_settings
    from services.agent.agent_reach.contracts import ReachRequest
    from pydantic import ValidationError

    monkeypatch.setattr(get_settings(), "agent_reach_enabled", True)
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    args = dict(task="查询纸张", platform="auto", action="search", query="纸张", max_results=3)
    invalid = {**args, **patch}
    with pytest.raises(ValidationError):
        ReachRequest.model_validate(invalid)
    result, = await invoke(entry, executor, [tc("agent_reach", invalid, "bad")], monkeypatch)
    executor.handler.assert_not_awaited()
    if entry == "loop":
        assert "MODEL_TOOL_ARGUMENTS_INVALID" in result and "opaque-arg" not in result
    await invoke(entry, executor, [tc("agent_reach", args, "fixed")], monkeypatch)
    executor.handler.assert_awaited_once_with("agent_reach", args)


@pytest.mark.parametrize('entry', ['chat', 'loop'])
async def test_reach_duplicate_rejected_then_original_reference_retained(setup, monkeypatch, entry):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'agent_reach_enabled', True)
    ref = 'wref1_' + 'a' * 64
    executor = MockHandlerExecutor(agent_domain='general', tool_entrypoint='model',
                                   web_link_refs={ref: 'https://example.com/original?q=a%2Bb'})
    raw = '{"query":"original","task":"查询纸张","platform":"auto","action":"search","query":"paper"}'
    invalid = {'id': 'bad', 'name': 'agent_reach', 'arguments': raw}
    result, = await invoke(entry, executor, [invalid], monkeypatch)
    content = result if isinstance(result, str) else result.model_content('chat')
    assert 'MODEL_TOOL_ARGUMENTS_INVALID' in content and 'not_dispatched' in content
    executor.handler.assert_not_awaited()
    args = {'task': '读取纸张信息', 'action': 'read', 'url_ref': ref}
    await invoke(entry, executor, [tc('agent_reach', args, 'fixed')], monkeypatch)
    executor.handler.assert_awaited_once_with('agent_reach', args)


@pytest.mark.parametrize("action,child", [("list", True), ("pause", False)])
async def test_single_action_task_isolation(monkeypatch, setup, action, child):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    runtime = executor.tool_runtime
    call = ToolCall("one", "manage_scheduled_task", {"action": action})
    context = Mock(wraps=runtime.context)
    monkeypatch.setattr(runtime, "context", context)
    assert runtime.batches([call]) == ((False, (call,)),)
    read = ToolCall("read", "web_search", {"query": "x"})
    assert runtime.batches([read], isolate_single_read=True) == ((True, (read,)),)
    context.assert_not_called()
    assert runtime.batches([call], isolate_single_read=True) == ((child, (call,)),)
    context.assert_called_once_with("one")


@pytest.mark.parametrize("cancel", [False, True])
async def test_denied_single_chat_delivery(setup, monkeypatch, cancel):
    from contextvars import ContextVar

    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor.allowed_tool_names = set()
    harness = ChatHarness()
    marker = ContextVar("request")
    marker.set("request-1")
    delivered = asyncio.Event()
    receipts = []
    original = harness._execute_single_tool

    async def observe(*args):
        result = await original(*args)
        receipts.append((result[0]["id"], result[1].decision.outcome, marker.get()))
        delivered.set()
        if cancel:
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(harness, "_execute_single_tool", observe)
    calls = [tc("web_search", {"query": "x"}, "denied")]
    task = asyncio.create_task(invoke("chat", executor, calls, monkeypatch, harness))
    if cancel:
        await asyncio.wait_for(delivered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result, = await task
        assert not result.execution.handler_started
    assert receipts == [("denied", "deny", "request-1")]
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("name,args,counts", [
    ("web_search", {"query": "x"}, (2, 1, 0, 1)),
    ("social_crawler", {"platform": "xhs", "keywords": "x"}, (2, 1, 0, 1)),
    ("file_delete", {"files": ["delete.txt"]}, (5, 2, 1, 1)),
])
@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_single_policy_stages(entry, setup, monkeypatch, name, args, counts):
    from services.tools import policy as policy_module, runtime

    existing_files(setup[1], "delete.txt")
    executor = MockHandlerExecutor(
        agent_domain="general", tool_entrypoint="model", task_id="task1",
    )
    lifetime = Mock(wraps=runtime.ToolExecutionService.check_lifetime)
    monkeypatch.setattr(runtime.ToolRuntime, "check_lifetime", lifetime)
    monkeypatch.setattr(runtime.ToolExecutionService, "check_lifetime", lifetime)
    actions = Mock(wraps=policy_module.resolve_action)
    monkeypatch.setattr(policy_module, "resolve_action", actions)
    executor.tool_confirmer = AsyncMock(return_value=True)
    policy = executor.tool_runtime.policy
    service = executor.tool_runtime.service
    plan = Mock(wraps=policy.plan_batches)
    execute = AsyncMock(wraps=service.execute)
    resolve = Mock(wraps=runtime.resolve_file_call)
    refresh = AsyncMock(wraps=runtime.refresh_context)
    stages = []
    original = policy.decide
    parent = asyncio.current_task()

    def decide(tool, context, arguments, **kwargs):
        stages.append((refresh.await_count, resolve.call_count, bool(context.resource_versions),
                       executor.tool_confirmer.await_count, execute.await_count))
        assert context.call_id == "original" and context.entrypoint == "model"
        assert (asyncio.current_task() is parent) == (entry == "loop" or name == "file_delete")
        return original(tool, context, arguments, **kwargs)

    monkeypatch.setattr(policy, "plan_batches", plan)
    monkeypatch.setattr(service, "execute", execute)
    monkeypatch.setattr(runtime, "resolve_file_call", resolve)
    monkeypatch.setattr(policy, "decide", decide)
    monkeypatch.setattr(runtime, "refresh_context", refresh)
    await invoke(entry, executor, [tc(name, args, "original")], monkeypatch)
    plan.assert_not_called()
    assert actions.call_count == counts[0]
    if name == "file_delete":
        assert stages[:2] == [(0, 0, False, 0, 0), (1, 0, False, 0, 0)]
        assert stages[2:] == [(1, 1, False, 0, 0), (1, 1, True, 0, 0), (2, 1, True, 1, 1)]
    else:
        assert lifetime.call_count == 5
        assert stages == [(0, 0, False, 0, 0), (1, 0, False, 0, 1)]
        executor.handler.assert_awaited_once_with(name, args)
        assert executor.db.reads.count("org_members") == 1
    assert (len(stages), refresh.await_count, executor.tool_confirmer.await_count,
            executor.handler.await_count) == counts


@pytest.mark.parametrize("entry", ["chat", "loop"])
async def test_duplicate_calls_fail_before_dispatch(setup, monkeypatch, entry):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    calls = [tc("web_search", {"query": query}, "same") for query in ("a", "b")]
    expected = "Duplicate tool call_id" if entry == "chat" else "Missing or duplicate tool call ID"
    with pytest.raises(ValueError, match=expected):
        await invoke(entry, executor, calls, monkeypatch)
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("entry", ["direct", "chat", "loop"])
@pytest.mark.parametrize("change", ["revoke", "replace", "reject", "cancel"])
async def test_delete_after_confirmation_refresh(setup, monkeypatch, change, entry):
    from services.tools import runtime

    existing_files(setup[1], "delete.txt")
    event = asyncio.Event()
    executor = MockHandlerExecutor(
        agent_domain="general", tool_entrypoint="model", task_id="task1", cancellation_event=event,
    )

    async def approve(*_):
        if change == "revoke":
            executor.db.active = False
        if change == "replace":
            (setup[1] / "org/o1/u1/delete.txt").write_text("changed during approval")
        return change != "reject"

    executor.tool_confirmer = AsyncMock(side_effect=approve)
    refresh = runtime.refresh_context

    async def refresh_and_cancel(*args):
        context = await refresh(*args)
        assert context.entrypoint == "model"
        if change == "cancel" and executor.tool_confirmer.await_count:
            event.set()
        return context

    tracked = AsyncMock(side_effect=refresh_and_cancel)
    monkeypatch.setattr(runtime, "refresh_context", tracked)
    args = {"files": ["delete.txt"]}
    pending = (executor.tool_runtime.execute("file_delete", args) if entry == "direct"
               else invoke(entry, executor, [tc("file_delete", args)], monkeypatch))
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        result = await pending
        if entry == "direct":
            assert not result.execution.handler_started
    executor.tool_confirmer.assert_awaited_once()
    assert executor.tool_confirmer.await_args.args[1].resource_versions
    assert tracked.await_count == 2
    executor.handler.assert_not_awaited()


async def test_web_budget_expires_during_replay(setup):
    budget = SimpleNamespace(remaining=30)
    executor = MockHandlerExecutor(
        agent_domain="general", tool_entrypoint="model", execution_budget=budget,
    )
    executor.tool_confirmer = AsyncMock()

    async def replay(call, context, decision):
        assert context.entrypoint == "model"
        budget.remaining = 0

    result = await executor.tool_runtime.execute(
        "web_search", {"query": "x"}, lifecycle=SimpleNamespace(replay=replay),
    )
    assert isinstance(result.exception, TimeoutError)
    executor.tool_confirmer.assert_not_awaited()
    executor.handler.assert_not_awaited()


async def test_read_denial_then_invalid_arguments_leave_id_available(setup):
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    execute = executor.tool_runtime.execute
    executor.db.active = False
    denied = await execute("web_search", {"query": ""}, call_id="same")
    assert denied.decision.outcome == "deny"
    executor.db.active = True
    invalid = await execute("web_search", {"query": ""}, call_id="same")
    assert isinstance(invalid.exception, ValueError)
    assert "$.query" in str(invalid.exception)
    executor.handler.assert_not_awaited()
    results = await asyncio.gather(*(
        execute("web_search", {"query": "x"}, call_id="same") for _ in range(2)
    ))
    assert sum(r.execution.handler_started for r in results) == 1
    executor.handler.assert_awaited_once_with("web_search", {"query": "x"})


@pytest.fixture
def managed_read(setup):
    from uuid import uuid4
    from services.task_execution.native_results import lifecycle_for
    from tests.test_task_execution_native_results import case

    state, context, actor, handler, *_ = case()
    org_id = uuid4()
    actor.task_execution_state = state.model_copy(update={"org_id": org_id})
    context = replace(context, org_id=str(org_id))
    executor = MockHandlerExecutor(
        user_id=context.actor_user_id, org_id=context.org_id,
        conversation_id=context.conversation_id, task_id=context.task_id,
        agent_domain="general", tool_entrypoint="model",
    )
    runtime = executor.tool_runtime
    store = handler._actor_invocation_store

    async def run():
        lifecycle = lifecycle_for(handler, context, runtime.registry, "web_search")
        return await runtime.execute("web_search", {"query": "x"}, call_id="original", lifecycle=lifecycle)

    return executor, store, run


async def test_managed_read_lookup_miss_and_replay(managed_read, monkeypatch):
    executor, store, run = managed_read
    runtime = executor.tool_runtime
    stages = []
    decide = runtime.policy.decide

    def decisions(*args, **kwargs):
        stages.append(("policy", executor.db.reads.count("org_members")))
        return decide(*args, **kwargs)

    lookup = store.lookup

    def read(**kwargs):
        stages.append(("lookup", executor.handler.await_count))
        return lookup(**kwargs)

    monkeypatch.setattr(store, "lookup", read)
    monkeypatch.setattr(runtime.policy, "decide", decisions)

    first = await run()
    assert first.execution.handler_started
    assert stages == [("policy", 0), ("policy", 1), ("lookup", 0), ("policy", 2), ("policy", 3)]
    stages.clear()
    replay = await run()
    assert replay.execution.replayed
    assert stages == [("policy", 3), ("policy", 4), ("lookup", 1), ("policy", 5)]
    executor.handler.assert_awaited_once()


async def test_read_revision_gate_blocks_dispatch(setup):
    from tests.test_task_execution_native_results import case
    from services.task_execution.contracts import TaskError

    state, context, *_ = case()
    executor = MockHandlerExecutor(
        user_id=context.actor_user_id, org_id=context.org_id,
        conversation_id=context.conversation_id, task_id=context.task_id,
        agent_domain="general", tool_entrypoint="model", image_execution_token="token",
    )
    executor._task_execution_state = state
    executor.db.rpc = Mock()
    executor.db.rpc.return_value.execute.return_value.data = {"outcome": "changed"}
    result = await executor.tool_runtime.execute("web_search", {"query": "x"})
    assert isinstance(result.exception, TaskError)
    assert executor.db.rpc.call_args.args[0] == "check_agent_task_revision_gate"
    assert executor.db.rpc.call_args.args[1]["p_requirements_revision"] == state.requirements_revision
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("hit", [False, True], ids=["miss", "hit"])
async def test_managed_read_membership_revoked_during_lookup(managed_read, monkeypatch, hit):
    from services.tools import result_payload

    executor, store, run = managed_read
    if hit:
        assert (await run()).execution.handler_started
        executor.handler.reset_mock()
    restore = Mock(wraps=result_payload.restore_result)
    monkeypatch.setattr(result_payload, "restore_result", restore)
    table = executor.db.table
    lookup = store.lookup
    events = []
    active = True

    def read_table(name):
        query = table(name)
        if name == "org_members":
            def member():
                events.append("active" if active else "inactive")
                return SimpleNamespace(data={"status": events[-1]})
            query.execute = member
        return query

    def revoke(**kwargs):
        nonlocal active
        row = lookup(**kwargs)
        events.append("hit" if row else "miss")
        active = False
        return row

    monkeypatch.setattr(executor.db, "table", read_table)
    monkeypatch.setattr(store, "lookup", revoke)
    begin = Mock(wraps=store.begin)
    monkeypatch.setattr(store, "begin", begin)
    result = await run()
    assert result.decision.outcome == "deny"
    assert result.decision.reason == "identity_or_authorization_unavailable"
    assert not result.execution.replayed and not result.execution.handler_started
    assert events == ["active", "hit" if hit else "miss", "inactive"]
    restore.assert_not_called()
    begin.assert_not_called()
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("field", ["task_id", "conversation_id", "tool_entrypoint",
                                    "execution_budget", "cancellation_event"])
async def test_managed_read_cannot_rebind_inflight_request(managed_read, monkeypatch, field):
    executor, store, run = managed_read
    lookup = store.lookup

    def change(**kwargs):
        row = lookup(**kwargs)
        replacement = {"execution_budget": SimpleNamespace(remaining=30),
                       "cancellation_event": asyncio.Event(), "tool_entrypoint": "legacy_internal"}
        setattr(executor, field, replacement.get(field, "different"))
        return row

    monkeypatch.setattr(store, "lookup", change)
    result = await run()
    assert isinstance(result.exception, PermissionError)
    assert not result.execution.handler_started and not store.rows
    executor.handler.assert_not_awaited()


async def test_managed_read_permit_uses_last_policy_facts(managed_read, monkeypatch):
    executor, store, run = managed_read
    service = executor.tool_runtime.service
    decisions = []
    decide = service.policy.decide
    approve = Mock(wraps=service.dispatcher._approve)

    def observe(*args, **kwargs):
        decisions.append(decide(*args, **kwargs))
        return decisions[-1]

    monkeypatch.setattr(service.policy, "decide", observe)
    monkeypatch.setattr(service.dispatcher, "_approve", approve)
    assert (await run()).execution.handler_started
    assert approve.call_args.args[-1] is decisions[-1]
    assert (await run()).execution.replayed
    approve.assert_called_once()


async def test_web_mode_checks_keep_live_refresh(setup, monkeypatch):
    from unittest.mock import Mock
    from services.tools import runtime as module

    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor.handler.return_value = AgentResult(summary="ok", status="success")
    runtime = executor.tool_runtime
    decide = Mock(wraps=runtime.policy.decide)
    mode = Mock(wraps=runtime.policy._mode_reason)
    refresh = AsyncMock(wraps=module.refresh_context)
    monkeypatch.setattr(runtime.policy, "decide", decide)
    monkeypatch.setattr(runtime.policy, "_mode_reason", mode)
    monkeypatch.setattr(module, "refresh_context", refresh)
    await runtime.execute("web_search", {"query": "x"}, call_id="web")
    executor.handler.assert_awaited_once()
    assert (decide.call_count, refresh.await_count, mode.call_count) == (2, 1, 2)


@pytest.mark.parametrize("answer,reason", [
    (False, "confirmation_rejected"),
    (asyncio.TimeoutError(), "confirmation_expired"),
    (ConnectionError(), "confirmation_unconfirmed"),
    ("true", "confirmation_unconfirmed"),
])
async def test_only_explicit_refusal_is_rejection(setup, answer, reason):
    existing_files(setup[1], "a.txt")
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = (AsyncMock(side_effect=answer) if isinstance(answer, Exception)
                               else AsyncMock(return_value=answer))
    result = await executor.tool_runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")
    assert result.decision.reason == reason
    executor.handler.assert_not_awaited()


@pytest.mark.parametrize("result", [True, False, "disconnect", "expired"])
async def test_actor_confirmation_never_uses_local_waiter(setup, monkeypatch, result):
    from datetime import datetime, timedelta, timezone
    from services import tool_confirmation_receipts as receipts
    from services.conversation_state import ConversationState

    manager, root = setup
    existing_files(root, "a.txt")
    harness = actor_harness(InvocationStore())
    harness._actor_runtime = Mock(state=ConversationState.RUNNING_MODEL)
    manager.wait_for_confirm = AsyncMock(side_effect=AssertionError("local answer cannot authorize Actor"))
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = lambda call, ctx, decision: harness._confirm_tool_call(call, ctx, decision, "m1")
    expiry = datetime.now(timezone.utc) + timedelta(seconds=-1 if result == "expired" else 30)
    ticket = dict(tool_call_id="approval2:one", expires_at=expiry.isoformat())
    consume, close = Mock(side_effect=[None, result]), Mock()
    monkeypatch.setattr(receipts, "issue_confirmation", Mock(return_value=ticket))
    monkeypatch.setattr(receipts, "consume_confirmation", consume)
    monkeypatch.setattr(receipts, "close_confirmation", close)
    if result == "disconnect":
        manager.send_to_task_or_user.side_effect = ConnectionError()
    outcome = await executor.tool_runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")
    assert executor.handler.await_count == int(result is True), repr(outcome.exception)
    if result == "expired":
        manager.send_to_task_or_user.assert_not_awaited()
        assert outcome.decision.reason == "confirmation_expired"
    else:
        payload = manager.send_to_task_or_user.await_args.args[-1]["payload"]
        assert payload["tool_call_id"] == ticket["tool_call_id"]
        assert payload["expires_at"] == ticket["expires_at"]
        assert 0 < payload["timeout"] <= 30
        assert "lease" not in str(payload)
    assert consume.call_count == (2 if type(result) is bool else 1)
    manager.wait_for_confirm.assert_not_awaited()
    close.assert_called_once_with(user_id="u1", org_id="o1", task_id="task1", conversation_id="c1",
                                  execution_token="lease", tool_call_id=ticket["tool_call_id"])


async def test_actor_issue_interrupted_closes_unpublished_window(setup, monkeypatch):
    from threading import Event
    from services import tool_confirmation_receipts as receipts

    harness = actor_harness(InvocationStore())
    loop, started, release = asyncio.get_running_loop(), asyncio.Event(), Event()
    def issue(**kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return {"tool_call_id": "approval2:interrupted"}
    publish, close = AsyncMock(), Mock()
    monkeypatch.setattr(receipts, "issue_confirmation", issue)
    monkeypatch.setattr(receipts, "close_confirmation", close)
    scope = dict(user_id="u1", org_id="o1", task_id="task1", conversation_id="c1")
    waiter = asyncio.create_task(harness._wait_for_tool_confirmation(
        scope=scope, tool_call_id="call", binding_digest="digest", timeout=5, publish=publish))
    await asyncio.wait_for(started.wait(), timeout=3)
    waiter.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    publish.assert_not_awaited()
    close.assert_called_once_with(**scope, execution_token="lease", tool_call_id="approval2:interrupted")


@pytest.mark.parametrize("failure", ["refresh", "revoke", "cancel"])
@pytest.mark.parametrize("second", [True, False])
async def test_pre_reservation_failure_requires_fresh_approval(setup, monkeypatch, failure, second):
    from services.tools import runtime
    existing_files(setup[1], "a.txt")
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    refresh = runtime.refresh_context
    answers = iter([True, second])
    after_approval = asyncio.Event()

    async def approve(*_):
        after_approval.set()
        return next(answers)

    async def interrupt(*args, **kwargs):
        if after_approval.is_set():
            after_approval.clear()
            if failure == "refresh":
                raise RuntimeError("post-approval refresh failed")
            if failure == "cancel":
                raise asyncio.CancelledError
            executor.db.active = False
        return await refresh(*args, **kwargs)

    executor.tool_confirmer = AsyncMock(side_effect=approve)
    monkeypatch.setattr(runtime, "refresh_context", interrupt)

    async def attempt():
        return await executor.tool_runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")

    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await attempt()
    else:
        first = await attempt()
        assert not first.execution.handler_started
    executor.handler.assert_not_awaited()
    executor.tool_confirmer.assert_awaited_once()
    executor.db.active = True
    monkeypatch.setattr(runtime, "refresh_context", refresh)
    result = await attempt()
    assert result.execution.handler_started is second, repr(result.exception)
    assert executor.tool_confirmer.await_count == 2
    again = await attempt()
    assert not again.execution.handler_started
    assert executor.tool_confirmer.await_count == 2
    assert executor.handler.await_count == int(second)


async def test_concurrent_follower_never_inherits_owner_approval(setup, monkeypatch):
    from services.tools import runtime
    from services.tools.feedback import DuplicateInvocation
    existing_files(setup[1], "a.txt")
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = AsyncMock(return_value=True)
    refresh = runtime.refresh_context
    reached, proceed = asyncio.Event(), asyncio.Event()

    async def pause_once(*args, **kwargs):
        if executor.tool_confirmer.await_count and not reached.is_set():
            reached.set()
            await proceed.wait()
        return await refresh(*args, **kwargs)

    monkeypatch.setattr(runtime, "refresh_context", pause_once)

    async def attempt():
        return await executor.tool_runtime.execute("file_delete", {"files": ["a.txt"]}, call_id="same")

    owner = asyncio.create_task(attempt())
    try:
        await asyncio.wait_for(reached.wait(), 3)
        duplicate = await asyncio.wait_for(attempt(), 3)
        assert isinstance(duplicate.exception, DuplicateInvocation)
        executor.handler.assert_not_awaited()
    finally:
        proceed.set()
        completed = await owner
    assert completed.execution.handler_started
    executor.tool_confirmer.assert_awaited_once()
    executor.handler.assert_awaited_once()
