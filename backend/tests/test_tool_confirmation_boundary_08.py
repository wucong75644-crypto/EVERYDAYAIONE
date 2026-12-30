"""F08-01: real WS → scoped waiter → Policy/Dispatcher; business IO is trapped."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from api.routes import ws
from services import tool_confirmation_receipts as receipts
from tests.test_tool_production_integration import ChatHarness, setup, existing_files
from tests.tool_runtime_support import MockHandlerExecutor


def task_row(actor=False):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=1)
    return dict(id="00000000-0000-0000-0000-000000000001", client_task_id="task1",
                user_id="u1", conversation_id="c1", status="running", type="chat",
                delivery_context={"actor": actor}, turn_id="turn1", org_id="o1",
                execution_token="token", execution_attempt=1, lease_expires_at=expiry,
                generation="generation", scope="scope", windows={"approval2:test": {
                    "generation": "generation", "binding": "digest", "expires_at": expiry.isoformat(),
                }})


def locked_task(monkeypatch, row, *, db_error=False):
    """Only the DB lock is fake; exercise actual receipt and decision checks."""
    tx = Mock()
    tx._cursor.fetchone.return_value = None

    @contextmanager
    def locked(*, user_id, task_id, org_id, conversation_id):
        if db_error:
            raise RuntimeError("database unavailable")
        if (not row or row["client_task_id"] != task_id or row["user_id"] != user_id
                or row["org_id"] != org_id or row["conversation_id"] != conversation_id):
            raise receipts.InvalidConfirmation
        yield tx, row

    monkeypatch.setattr(receipts, "_locked", locked)
    monkeypatch.setattr(receipts, "_now", lambda _: datetime.now(timezone.utc))
    return tx


@pytest.mark.parametrize("scenario", [
    "string_false", "foreign_actor", "true", "false", "legacy_true",
    "wrong_task", "wrong_conversation", "missing_approved", "null", "number",
    "persist_failure", "unknown_task", "foreign_actor_fullscope", "task_wrong_owner", "task_wrong_conversation", "task_stopped",
])
async def test_confirmation_response_cannot_bypass_execution_boundary(setup, monkeypatch, scenario):
    manager, root = setup
    existing_files(root, "fixture.txt")
    monkeypatch.setattr(ws, "ws_manager", manager)
    manager.send_to_connection = AsyncMock()
    row = task_row()
    if scenario == "unknown_task": row = None
    if scenario == "task_wrong_owner": row["user_id"] = "other-user"
    if scenario == "task_wrong_conversation": row["conversation_id"] = "other-conversation"
    if scenario == "task_stopped": row["status"] = "completed"
    locked_task(monkeypatch, row, db_error=scenario == "persist_failure")
    persist = Mock(wraps=receipts.confirmation_receipt)
    monkeypatch.setattr(receipts, "confirmation_receipt", persist)
    original_wait = manager.wait_for_confirm
    async def bounded_wait(call_id, **kw):
        kw["timeout"] = .05
        return await original_wait(call_id, **kw)
    monkeypatch.setattr(manager, "wait_for_confirm", bounded_wait)
    harness = ChatHarness()
    executor = MockHandlerExecutor(agent_domain="general", task_id="task1")
    executor.tool_confirmer = lambda call, ctx, decision: harness._confirm_tool_call(call, ctx, decision, "m1")
    cache = Mock()
    # This legacy lifecycle does not implement the optional async binding hook.
    lifecycle = Mock(bind_resolved_arguments=None, replay=AsyncMock(return_value=None), begin=AsyncMock(return_value=None), complete=AsyncMock(),
        prepare_file_resume=None, requires_fresh_read=False, records_cache_consumption=False)

    completed = []
    async def send(*items, org_id):
        assert org_id == "o1"
        request = items[-1]
        if request["type"] != "tool_confirm_request":
            return
        payload = {"tool_call_id": request["payload"]["tool_call_id"], "task_id": "task1", "conversation_id": "c1", "approved": True}
        actor = "u1"
        if scenario == "string_false": payload["approved"] = "false"
        if scenario == "false": payload["approved"] = False
        if scenario == "null": payload["approved"] = None
        if scenario == "number": payload["approved"] = 1
        if scenario == "missing_approved": payload.pop("approved")
        if scenario in {"foreign_actor", "legacy_true"}:
            payload.pop("task_id")
            payload.pop("conversation_id")
        if scenario in {"foreign_actor", "foreign_actor_fullscope"}: actor = "other-user"
        if scenario == "wrong_task": payload["task_id"] = "other-task"
        if scenario == "wrong_conversation": payload["conversation_id"] = "other-conversation"
        await ws._handle_message("test-connection", actor, {"type": "tool_confirm_response", "payload": payload}, org_id="o1")

        completed.append(org_id)
    manager.send_to_task_or_user = AsyncMock(side_effect=send)
    result = await executor.tool_runtime.execute("file_delete", {"files": ["fixture.txt"]}, call_id="danger-call", cache=cache, lifecycle=lifecycle)
    assert completed == ["o1"]
    approved = scenario in {"true", "legacy_true"}
    assert executor.handler.await_count == int(approved), repr(result.exception)
    assert lifecycle.begin.await_count == int(approved)
    if not approved:
        cache.get.assert_not_called()
        assert not result.execution.handler_started
    if scenario == "legacy_true":
        assert persist.call_args.kwargs["task_id"] == "task1"
        assert persist.call_args.kwargs["conversation_id"] == "c1"
    assert (root / "org/o1/u1/fixture.txt").read_text() == "test"
    assert not manager._pending_confirms


@pytest.mark.parametrize("bad", ["false", "true", 0, 1, None, [], {}])
async def test_untrusted_values_do_not_consume_waiter(bad):
    from services.websocket_manager import WebSocketManager
    manager = WebSocketManager()
    scope = dict(actor_user_id="actor", task_id="task", conversation_id="conversation")
    waiter = asyncio.create_task(manager.wait_for_confirm("approval", timeout=1, **scope))
    await asyncio.sleep(0)
    assert manager.resolve_confirm("approval", bad, **scope) is False
    assert manager.resolve_confirm("approval", True, **scope) is True
    assert await waiter is True


@pytest.mark.parametrize("first", [True, False])
async def test_first_response_wins_and_conflicts_cannot_flip_it(first):
    from services.websocket_manager import WebSocketManager
    manager = WebSocketManager()
    scope = dict(actor_user_id="actor", task_id="task", conversation_id="conversation")
    waiter = asyncio.create_task(manager.wait_for_confirm("approval", timeout=1, **scope))
    await asyncio.sleep(0)
    assert manager.resolve_confirm("approval", first, **scope)
    assert manager.resolve_confirm("approval", first, **scope)
    assert not manager.resolve_confirm("approval", not first, **scope)
    assert await waiter is first
    assert not manager.resolve_confirm("approval", True, **scope)


@pytest.mark.parametrize("bad_scope", [
    {}, {"actor_user_id": "actor"}, {"task_id": "task", "conversation_id": "conversation"},
    {"actor_user_id": "owner", "task_id": "task", "conversation_id": "conversation"},
    {"actor_user_id": "actor", "task_id": "other", "conversation_id": "conversation"},
])
async def test_missing_or_foreign_binding_is_not_optional(bad_scope):
    from services.websocket_manager import WebSocketManager
    manager = WebSocketManager()
    scope = dict(actor_user_id="actor", task_id="task", conversation_id="conversation")
    waiter = asyncio.create_task(manager.wait_for_confirm("approval", timeout=1, **scope))
    await asyncio.sleep(0)
    assert not manager.resolve_confirm("approval", True, **bad_scope)
    assert manager.resolve_confirm("approval", False, **scope)
    assert await waiter is False


@pytest.mark.parametrize("case", ["cancelled", "expired", "duplicate_registration"])
async def test_confirmation_lifetime(case):
    from services.websocket_manager import WebSocketManager
    manager = WebSocketManager()
    scope = dict(actor_user_id="actor", task_id="task", conversation_id="conversation")
    waiter = asyncio.create_task(manager.wait_for_confirm("approval", timeout=1, **scope))
    await asyncio.sleep(0)
    if case == "duplicate_registration":
        with pytest.raises(ValueError, match="already_pending"):
            await manager.wait_for_confirm("approval", **scope)
        assert manager.resolve_confirm("approval", False, **scope)
        assert await waiter is False
    else:
        if case == "expired":
            manager._pending_confirms["approval"].deadline = 0
            assert not manager.resolve_confirm("approval", True, **scope)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError): await waiter
    assert not manager._pending_confirms
    assert not manager.resolve_confirm("approval", True, **scope)


@pytest.mark.parametrize("actor", [True, False])
@pytest.mark.parametrize("case", ["approved", "rejected", "wrong_actor", "missing_scope", "stopped", "wrong_conversation", "db_error"])
async def test_remote_ws_requires_durable_actor_scope(monkeypatch, actor, case):
    from services.websocket_manager import WebSocketManager
    manager = WebSocketManager()  # no local waiter: separate Actor process
    manager.send_to_connection = AsyncMock()
    monkeypatch.setattr(ws, "ws_manager", manager)
    row = task_row(actor=actor)
    if case == "stopped": row["status"] = "completed"
    if case == "wrong_conversation": row["conversation_id"] = "other"
    locked_task(monkeypatch, row, db_error=case == "db_error")
    store = Mock()
    store.append_locked.return_value = {"outcome": "enqueued", "already_enqueued": False}
    monkeypatch.setattr(receipts, "DatabaseConversationCommandStore", lambda _: store)
    payload = dict(tool_call_id="approval2:test" if actor else "legacy:test",
                   task_id="task1", conversation_id="c1", approved=case != "rejected")
    if case == "missing_scope":
        payload.pop("conversation_id")
    user = "other-user" if case == "wrong_actor" else "u1"
    await ws._handle_message("connection", user, dict(type="tool_confirm_response", payload=payload), org_id="o1")
    expected = actor and case in {"approved", "rejected"}
    assert store.append_locked.call_count == int(expected)
    manager.send_to_connection.assert_awaited_once()
    reply = manager.send_to_connection.await_args.args[1]
    assert reply["type"] == "tool_confirm_receipt"
    assert reply["payload"]["status"] == ("recorded" if expected else "unconfirmed")
    if expected:
        kwargs = store.append_locked.call_args.kwargs
        assert kwargs["command_type"].value == "approval_result"
        assert kwargs["dedupe_key"] == "approval:approval2:test"
        assert kwargs["payload"]["approved"] is (case == "approved")
        consume = Mock(return_value=kwargs["payload"]["approved"])
        monkeypatch.setattr(receipts, "consume_confirmation", consume)
        harness = ChatHarness()
        harness._actor_cancellation_event = asyncio.Event()
        scope = dict(user_id=user, org_id="o1", task_id="task1", conversation_id="c1")
        decision = await harness._poll_durable_tool_confirmation(
            scope=scope, token="token", tool_call_id="approval2:test",
            binding_digest="digest", timeout=1)
        assert decision is (case == "approved")
        consume.assert_called_once_with(**scope, execution_token="token",
                                        tool_call_id="approval2:test", binding_digest="digest")


@pytest.mark.parametrize("existing", [True, False, "true", "false", 1, None])
async def test_persisted_response_retries_compare_exact_boolean(monkeypatch, existing):
    row = task_row(actor=True)
    tx = locked_task(monkeypatch, row)
    window = row["windows"]["approval2:test"]
    tx._cursor.fetchone.return_value = dict(event_type="approval_result", status="applied", turn_id=row["turn_id"],
        payload=dict(window, user_id="u1", scope="scope", turn_id=row["turn_id"],
                     tool_call_id="approval2:test", approved=existing))
    store = Mock()
    monkeypatch.setattr(receipts, "DatabaseConversationCommandStore", store)
    reply = receipts.confirmation_receipt(user_id="u1", org_id="o1", task_id="task1",
                                           conversation_id="c1", tool_call_id="approval2:test", approved=True)
    assert (reply["status"] == "recorded") is (existing is True)
    assert (reply["status"] == "conflict") is (existing is False)
    store.assert_not_called()


async def test_legacy_loop_installs_actor_binding_before_publishing(monkeypatch):
    from services.websocket_manager import WebSocketManager
    from tests.test_tool_confirm import TestRequestUserConfirm
    manager = WebSocketManager()
    monkeypatch.setattr("services.websocket_manager.ws_manager", manager)
    helper = TestRequestUserConfirm()
    loop, context = helper._make_executor(), helper._make_hook_ctx("task1")
    async def respond(*_, org_id):
        assert org_id == (context.org_id or None)
        identifier = _[-1]["payload"]["tool_call_id"]
        assert identifier != "approval"
        assert manager.resolve_confirm(identifier, True, actor_user_id=context.user_id, org_id=org_id,
                                       task_id=context.task_id, conversation_id=context.conversation_id)
    manager.send_to_task_or_user = AsyncMock(side_effect=respond)
    assert await loop._request_user_confirm("erp_execute", {}, "approval", context) is None
    assert not manager._pending_confirms
