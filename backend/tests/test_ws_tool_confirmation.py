"""WebSocket 工具确认的任务归属与 Actor 持久化边界测试。"""

from __future__ import annotations

from types import SimpleNamespace
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.routes import ws
from services.conversation_commands import CommandType
from services import tool_confirmation_receipts as receipts
from services.websocket_manager import WebSocketManager
from services.handlers.chat_tool_mixin import ChatToolMixin


def _task(*, actor: bool, conversation_id: str = "conversation-1"):
    return {
        "id": "task-1",
        "type": "chat",
        "status": "running",
        "conversation_id": conversation_id,
        "turn_id": "turn-1",
        "delivery_context": {"actor": actor},
    }


@pytest.fixture
def confirmation_socket(monkeypatch):
    manager = WebSocketManager()
    manager.send_to_connection = AsyncMock()
    monkeypatch.setattr(ws, "ws_manager", manager)
    store = MagicMock()
    monkeypatch.setattr(receipts, "confirmation_receipt", store)

    async def receive(kind, key, *, user="u", org="org", **payload):
        manager.send_to_connection.reset_mock()
        await ws._handle_message("conn", user, {
            "type": "tool_confirm_" + kind,
            "payload": dict(tool_call_id=key, task_id="t", conversation_id="c", **payload),
        }, org_id=org)
        manager.send_to_connection.assert_awaited_once()
        return manager.send_to_connection.await_args.args[1]

    return manager, store, receive


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [True, False])
async def test_recorded_decision_readback_only_queries_original_scope(confirmation_socket, choice):
    manager, store, receive = confirmation_socket
    store.return_value = dict(status="recorded", approved=choice, expires_at="2026-01-01T00:00:00Z")
    first = await receive("response", "approval2:issued", approved=choice)
    again = await receive("query", "approval2:issued")
    assert first["type"] == again["type"] == "tool_confirm_receipt"
    assert first["payload"] == again["payload"] == dict(
        tool_call_id="approval2:issued", task_id="t", conversation_id="c", **store.return_value)
    assert [args.kwargs for args in store.call_args_list] == [
        dict(tool_call_id="approval2:issued", task_id="t", conversation_id="c",
             user_id="u", org_id="org", approved=value) for value in (choice, None)]
    bad = await receive("query", "approval2:issued", approved=choice)
    assert bad["type"] == "error"
    assert store.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["recorded", "legacy", "unconfirmed", "expired"])
async def test_actor_never_resolves_local_waiter(confirmation_socket, reply):
    manager, store, receive = confirmation_socket
    scope = dict(actor_user_id="u", task_id="t", conversation_id="c", org_id="org")
    waiter = asyncio.create_task(manager.wait_for_confirm("approval2:issued", **scope))
    await asyncio.sleep(0)
    try:
        store.return_value = dict(status=reply)
        if reply == "recorded":
            store.return_value["approved"] = True
        response = await receive("response", "approval2:issued", approved=True)
        assert response["payload"]["status"] == ("unconfirmed" if reply == "legacy" else reply)
        assert not manager._pending_confirms["approval2:issued"].event.is_set()
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [True, False])
async def test_non_actor_read_only_until_response_and_unconfirmed_after_waiter_exit(confirmation_socket, choice):
    manager, store, receive = confirmation_socket
    store.return_value = dict(status="legacy")
    scope = dict(actor_user_id="u", task_id="t", conversation_id="c", org_id="org")
    waiter = asyncio.create_task(manager.wait_for_confirm("legacy:key", timeout=1, **scope))
    await asyncio.sleep(0)
    result = await receive("query", "legacy:key")
    assert result["payload"]["status"] == "pending"
    foreign = await receive("response", "legacy:key", org=None, approved=choice)
    assert foreign["payload"]["status"] == "unconfirmed"
    assert not manager._pending_confirms["legacy:key"].event.is_set()
    result = await receive("response", "legacy:key", approved=choice)
    assert result["payload"]["status"] == "recorded"
    assert result["payload"]["approved"] is choice
    assert await waiter is choice
    lost = await receive("query", "legacy:key")
    assert lost["payload"]["status"] == "unconfirmed"
    assert "approved" not in lost["payload"]


@pytest.mark.asyncio
async def test_legacy_lifetime_is_bounded_by_published_deadline():
    manager = WebSocketManager()
    with pytest.raises(asyncio.TimeoutError):
        await manager.wait_for_confirm("legacy:expired", timeout=60, raise_on_timeout=True,
                                        expires_at="2000-01-01T00:00:00+00:00")
    assert not manager._pending_confirms


@pytest.mark.asyncio
async def test_durable_approval_uses_exact_event_without_duplicate_runtime_push():
    mixin = MagicMock()
    mixin._actor_cancellation_event = asyncio.Event()
    scope = dict(task_id="task-1", conversation_id="conversation-1", user_id="user-1", org_id=None)
    with patch.object(receipts, "consume_confirmation", return_value=True) as consume:
        approved = await ChatToolMixin._poll_durable_tool_confirmation(
            mixin, scope=scope, token="token-1", tool_call_id="approval2:tool-1",
            binding_digest="binding", timeout=1.0,
        )
    assert approved is True
    consume.assert_called_once_with(**scope, execution_token="token-1",
                                    tool_call_id="approval2:tool-1", binding_digest="binding")
    mixin._actor_runtime.push.assert_not_called()
    mixin._actor_command_store.acknowledge.assert_not_called()


@pytest.fixture
def active_steer(monkeypatch):
    # Unit tests supply store doubles. Real row locks and revocation are
    # exercised in test_steer_receipts_postgres with both database owners.
    from contextlib import nullcontext
    monkeypatch.setattr(ws.steer_admission, 'active_task_identity', lambda *_: True)
    monkeypatch.setattr(ws.steer_admission, 'admission', lambda db, *_: nullcontext(db))


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [None, "fb7da576-4aef-4dc4-a5ff-a53728d3f460"])
async def test_actor_steer_is_durable_and_wakes_conversation_worker(request_id, active_steer):
    task = _task(actor=True)
    control_tasks = SimpleNamespace(
        running=task,
        paused=None,
        to_router_state=lambda: {},
    )
    store = MagicMock()
    store.append_locked.return_value = {"outcome": "enqueued", "event_id": "saved-steer", "payload": {"message": "请改为简短回答"}}
    wakeup = MagicMock()
    wakeup.publish = AsyncMock()

    with patch.object(ws, "get_db", return_value=MagicMock()), \
         patch.object(ws, "load_control_tasks", return_value=control_tasks), \
         patch.object(
             ws.ConversationControlRouter,
             "route",
             new_callable=AsyncMock,
             return_value=SimpleNamespace(action=ws.ControlAction.NONE),
         ), \
         patch.object(ws, "DatabaseConversationCommandStore", return_value=store), \
         patch.object(ws.ws_manager, "send_to_connection", new_callable=AsyncMock) as send, \
         patch(
             "services.conversation_worker.RedisConversationWakeup",
             return_value=wakeup,
         ):
        await ws._handle_message(
            "conn-1",
            "user-1",
            {
                "type": "user_steer",
                "payload": {
                    "task_id": "task-1",
                    "conversation_id": "conversation-1",
                    "message": "请改为简短回答",
                    **({"request_id": request_id} if request_id else {}),
                },
            },
            org_id="org-1",
        )

    store.append_locked.assert_called_once()
    kwargs = store.append_locked.call_args.kwargs
    assert kwargs["command_type"] is CommandType.STEER
    assert kwargs["payload"] == {"message": "请改为简短回答"}
    wakeup.publish.assert_awaited_once_with("conversation-1", "org-1")
    if request_id:
        assert kwargs["dedupe_key"] == f"steer:{request_id}"
        receipt = send.await_args.args[1]
        assert receipt["type"] == "steer_result"
        assert receipt["payload"] == {"request_id": request_id, "outcome": "enqueued", "event_id": "saved-steer"}
    else:
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_steer_retry_reads_original_receipt_after_task_has_ended(active_steer):
    request_id = "fb7da576-4aef-4dc4-a5ff-a53728d3f460"
    with patch.object(ws, "get_db", return_value=MagicMock()), \
         patch.object(ws, "_find_steer_receipt", return_value="saved-steer") as find, \
         patch.object(ws, "load_control_tasks") as active, \
         patch.object(ws.ws_manager, "send_to_connection", new_callable=AsyncMock) as send:
        await ws._handle_message("conn-1", "user-1", {
            "type": "user_steer", "payload": {
                "task_id": "task-1", "conversation_id": "conversation-1",
                "request_id": request_id, "message": "改为白底", "retry": True,
            },
        }, org_id="org-1")
    active.assert_not_called()
    assert find.call_args.kwargs == {
        "task_id": "task-1", "conversation_id": "conversation-1", "user_id": "user-1",
        "org_id": "org-1", "request_id": request_id, "message": "改为白底", "attachments": (),
    }
    assert send.await_args.args[1]["payload"]["event_id"] == "saved-steer"


@pytest.mark.asyncio
async def test_steer_completion_race_returns_closed_receipt_instead_of_disconnect(active_steer):
    task = _task(actor=True)
    control_tasks = SimpleNamespace(running=task, paused=None, to_router_state=lambda: {})
    store = MagicMock()
    store.append_locked.side_effect = RuntimeError('ACTOR_STEER_SCOPE_MISMATCH')
    with patch.object(ws, 'get_db', return_value=MagicMock()), \
         patch.object(ws, '_find_steer_receipt', return_value=None), \
         patch.object(ws, '_steer_window_closed', return_value=True), \
         patch.object(ws, 'load_control_tasks', return_value=control_tasks), \
         patch.object(ws.ConversationControlRouter, 'route', new=AsyncMock(return_value=SimpleNamespace(action=ws.ControlAction.NONE))), \
         patch.object(ws, 'DatabaseConversationCommandStore', return_value=store), \
         patch.object(ws.ws_manager, 'send_to_connection', new_callable=AsyncMock) as send:
        await ws._handle_message('conn-1', 'user-1', {'type': 'user_steer', 'payload': {
            'task_id': 'task-1', 'conversation_id': 'conversation-1', 'message': '补充：第5条改为海边灯塔。',
            'request_id': 'fb7da576-4aef-4dc4-a5ff-a53728d3f460'}}, org_id='org-1')
    assert send.await_args.args[1]['payload']['outcome'] == 'window_closed'
    store.append_locked.assert_called_once()


@pytest.mark.asyncio
async def test_steer_receipt_is_durable_before_best_effort_worker_wakeup(active_steer):
    task = _task(actor=True)
    store = MagicMock()
    store.append_locked.return_value = {'outcome': 'enqueued', 'event_id': 'saved', 'payload': {'message': '追加要求'}}
    wakeup = MagicMock()
    async def unavailable(*args):
        assert send.await_count == 1
        assert send.await_args.args[1]['payload']['outcome'] == 'enqueued'
        raise ConnectionError('wakeup unavailable')
    wakeup.publish = AsyncMock(side_effect=unavailable)
    with patch.object(ws, 'get_db', return_value=MagicMock()), \
         patch.object(ws, '_find_steer_receipt', return_value=None), \
         patch.object(ws, 'load_control_tasks', return_value=SimpleNamespace(running=task, paused=None, to_router_state=lambda: {})), \
         patch.object(ws.ConversationControlRouter, 'route', new=AsyncMock(return_value=SimpleNamespace(action=ws.ControlAction.NONE))), \
         patch.object(ws, 'DatabaseConversationCommandStore', return_value=store), \
         patch.object(ws.ws_manager, 'send_to_connection', new_callable=AsyncMock) as send, \
         patch('services.conversation_worker.RedisConversationWakeup', return_value=wakeup):
        await ws._handle_message('conn-1', 'user-1', {'type': 'user_steer', 'payload': {
            'task_id': 'task-1', 'conversation_id': 'conversation-1', 'message': '追加要求',
            'request_id': 'fb7da576-4aef-4dc4-a5ff-a53728d3f460'}}, org_id='org-1')
    store.append_locked.assert_called_once()
    assert send.await_count == 1


@pytest.mark.parametrize(('changes', 'closed'), [({}, True), ({'user_id': 'other'}, False),
    ({'org_id': 'other'}, False), ({'conversation_id': 'other'}, False), ({'status': 'running'}, False)])
def test_closed_window_receipt_requires_owned_scope_and_no_existing_event(changes, closed):
    from tests.conftest import MockSupabaseClient
    db = MockSupabaseClient()
    task = _task(actor=True)
    task.update(id='00000000-0000-4000-8000-000000000001', status='completed', user_id='user-1',
                org_id='org-1', conversation_id='conversation-1', type='chat')
    task.update(changes)
    db.set_table_data('tasks', [task])
    args = dict(task_id='00000000-0000-4000-8000-000000000001', conversation_id='conversation-1',
                user_id='user-1', org_id='org-1', request_id='request')
    assert ws._steer_window_closed(db, **args) is closed
    if closed:
        db.set_table_data('conversation_control_events', [{'id': 'event', 'task_id': task['id'],
            'event_type': 'steer', 'dedupe_key': 'steer:request'}])
        assert not ws._steer_window_closed(db, **args)
