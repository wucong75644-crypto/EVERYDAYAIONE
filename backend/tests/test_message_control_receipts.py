"""33f. The actual task transition, not HTTP completion, determines client state."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

from api.routes import task as routes
from services import conversation_task as controls
from services.conversation_control_router import ControlAction
from services.conversation_control_service import ConversationControlTasks, execute_control_action


@pytest.fixture
def window(monkeypatch):
    row = dict(id="row", client_task_id="push", execution_attempt=2,
               user_id="user", org_id=None, conversation_id="conv",
               assistant_message_id="msg", status="running", delivery_context={"actor": True})
    db = Mock()
    query = db.table.return_value
    for name in ("select", "eq", "in_", "is_"):
        getattr(query, name).return_value = query
    query.execute.return_value.data = [row]
    ws = SimpleNamespace(cancel_task=Mock(), publish_cancelled_gate=AsyncMock(), clear_cancelled_gate=AsyncMock())
    release = AsyncMock()
    monkeypatch.setattr(routes, "release_task_slot", release)
    monkeypatch.setattr("services.websocket_manager.ws_manager", ws)
    kwargs = dict(db=db, ctx=SimpleNamespace(user_id="user", org_id=None),
                  request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
                  message_id="msg")
    return row, ws, release, kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("action,outcome", [
    ("pause", "enqueued"), ("pause", "terminal"), ("pause", "stale_attempt"),
    ("cancel", "requested"), ("cancel", "terminal"),
])
async def test_requested_or_terminal_does_not_cancel_delivery(window, action, outcome):
    row, ws, release, kwargs = window
    rpc = kwargs["db"].rpc
    rpc.return_value.execute.return_value.data = {"outcome": outcome, "payload": {"private": True}}
    route = getattr(routes, f"{action}_task_by_message_id")
    result = await route(task_id="push", execution_attempt=2, **kwargs)
    assert result.get("paused_count", result.get("cancelled_count")) == 0
    assert result["requested_count"] == int(outcome in {"requested", "enqueued"})
    item, = result["tasks"]
    assert item["outcome"] == ("requested" if outcome == "enqueued" else outcome)
    assert item["execution_attempt"] == 2 and item["assistant_message_id"] == "msg"
    assert "payload" not in item
    if action == "pause":
        assert rpc.call_args.args[1]["p_payload"].obj["execution_attempt"] == 2
    ws.cancel_task.assert_not_called()
    ws.publish_cancelled_gate.assert_not_awaited()
    release.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "cancel", "resume"])
@pytest.mark.parametrize("target", [{"task_id": "other"}, {"execution_attempt": 1}])
async def test_stale_attempt_or_wrong_task_no_rpc(window, action, target):
    _, ws, release, kwargs = window
    result = await getattr(routes, f"{action}_task_by_message_id")(**target, **kwargs)
    assert not result.get("tasks")
    kwargs["db"].rpc.assert_not_called()
    ws.cancel_task.assert_not_called()
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_paused_is_idempotent(window):
    row, ws, release, kwargs = window
    row["status"] = "paused"
    result = await routes.pause_task_by_message_id(**kwargs)
    assert (result["paused_count"], result["requested_count"]) == (1, 0)
    kwargs["db"].rpc.assert_not_called()
    release.assert_not_awaited()
    ws.cancel_task.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["busy", "terminal", "enqueued"])
async def test_resume_only_notifies_after_success_and_preserves_commit(window, monkeypatch, outcome):
    row, ws, _, kwargs = window
    row["status"] = "paused"
    kwargs["db"].rpc.return_value.execute.return_value.data = {"outcome": outcome}
    wakeup = AsyncMock(side_effect=ConnectionError)
    monkeypatch.setattr("services.conversation_worker.RedisConversationWakeup", lambda: SimpleNamespace(publish=wakeup))
    result = await routes.resume_task_by_message_id(**kwargs)
    assert result["resumed_count"] == int(outcome == "enqueued")
    assert result["tasks"][0]["outcome"] == outcome
    assert ws.clear_cancelled_gate.await_count == wakeup.await_count == int(outcome == "enqueued")


def test_control_redirect_preserves_only_current_identity(window):
    row, _, _, kwargs = window
    kwargs["db"].rpc.return_value.execute.return_value.data = {
        "outcome": "cancelled", "task_id": "continuation", "payload": {"private": True},
    }
    result = execute_control_action(kwargs["db"], tasks=ConversationControlTasks(running=row),
                                    action=ControlAction.CANCEL, user_id="user", org_id=None)
    assert result == {"action": "cancel", "task_id": "continuation", "outcome": "cancelled", "conversation_id": "conv"}


def test_ambiguous_pause_target_requires_selection_but_allows_specific_window(window):
    from services.conversation_control_service import load_control_tasks
    row, _, _, kwargs = window
    db = kwargs["db"]
    query = db.table.return_value
    query.order.return_value = query.limit.return_value = query
    query.execute.return_value.data = [row, {**row, "id": "second", "client_task_id": "push2"}]
    args = dict(user_id="user", org_id=None)
    tasks = load_control_tasks(db, conversation_id="conv", **args)
    result = execute_control_action(db, tasks=tasks, action=ControlAction.PAUSE, **args)
    assert result["outcome"] == "ambiguous_target"
    db.rpc.assert_not_called()
    selected = load_control_tasks(db, conversation_id="conv", task_id="push2", **args)
    assert selected.running["id"] == "second" and not selected.multiple_running
    db.rpc.return_value.execute.return_value.data = {"outcome": "enqueued"}
    result = execute_control_action(db, tasks=selected, action=ControlAction.PAUSE, **args)
    assert result["outcome"] == "requested" and result["task_id"] == "second"
