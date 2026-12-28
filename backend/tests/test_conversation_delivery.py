"""ActorTerminalDelivery 单元测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.conversation_delivery import ActorTerminalDelivery


class _Query:
    def __init__(self, row):
        self._row = row

    def select(self, _fields):
        return self

    def eq(self, _field, _value):
        return self

    def maybe_single(self):
        return self

    async def execute(self):
        return SimpleNamespace(data=self._row)


class _DB:
    def __init__(self, task, message=None, delivery_state=None):
        self.task = task
        self.message = message
        self.delivery_state = delivery_state

    def table(self, name):
        return _Query(self.task if name == "tasks" else self.message)

    def rpc(self, _name, _params):
        return _Query(self.delivery_state)


class _WebSocket:
    def __init__(self):
        self.messages = []

    async def send_to_task_or_user(self, task_id, user_id, message, org_id=None):
        self.messages.append((task_id, user_id, org_id, message))


def _task(status, delivery_context=None):
    return {
        "id": "task-1",
        "external_task_id": "external-1",
        "client_task_id": "client-1",
        "conversation_id": "conv-1",
        "assistant_message_id": "message-1",
        "user_id": "user-1",
        "org_id": "org-1",
        "status": status,
        "request_params": {"_task_slot_id": "slot-1"},
        "error_message": "provider down",
        "delivery_context": delivery_context or {},
    }


def _message(status="completed"):
    return {
        "id": "message-1",
        "conversation_id": "conv-1",
        "content": [{"type": "text", "text": "完成"}],
        "role": "assistant",
        "created_at": "2026-07-17T00:00:00Z",
        "status": status,
        "credits_cost": 2,
    }


@pytest.mark.asyncio
async def test_completed_delivery_releases_slot_then_pushes_message(monkeypatch):
    released = []

    async def fake_release(task):
        released.append(task["id"])

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    websocket = _WebSocket()
    delivery = ActorTerminalDelivery(
        _DB(_task("completed"), _message()),
        websocket,
    )

    await delivery.notify(_task("running"), {"outcome": "committed"})

    assert released == ["task-1"]
    assert websocket.messages[0][0] == "client-1"
    assert websocket.messages[0][3]["type"] == "message_done"
    assert websocket.messages[0][3]["payload"]["credits_consumed"] == 2


@pytest.mark.asyncio
async def test_completed_delivery_includes_delivery_cursor(monkeypatch):
    async def fake_release(_task):
        return None

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    websocket = _WebSocket()
    delivery_state = {
        "outcome": "found",
        "session_id": "session-1",
        "stream_id": "stream-1",
        "execution_attempt": 2,
        "next_seq": 18,
    }
    delivery = ActorTerminalDelivery(
        _DB(_task("completed"), _message(), delivery_state),
        websocket,
    )

    await delivery.notify(_task("running"), {"outcome": "committed"})

    payload = websocket.messages[0][3]["payload"]
    assert payload["delivery_session_id"] == "session-1"
    assert payload["stream_id"] == "stream-1"
    assert payload["execution_attempt"] == 2
    assert payload["delivery_seq"] == 18


@pytest.mark.asyncio
async def test_failed_delivery_pushes_message_error(monkeypatch):
    async def fake_release(_task):
        return None

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    websocket = _WebSocket()
    task = {**_task("failed"), "fail_code": "MODEL_TIMEOUT"}
    message = _message("failed")
    message["content"] = [
        {"type": "skill_step", "status": "completed", "name": "参考图多方案提示词", "revision": "v1"},
        {"type": "text", "text": "部分输出"},
        {"type": "text", "text": "provider down"},
    ]
    delivery = ActorTerminalDelivery(_DB(task, message), websocket)

    await delivery.notify(_task("running"), {"outcome": "failed"})

    assert websocket.messages[0][3]["type"] == "message_error"
    assert websocket.messages[0][3]["payload"]["error"]["message"] == "provider down"
    assert websocket.messages[0][3]["payload"]["error"]["code"] == "MODEL_TIMEOUT"
    assert websocket.messages[0][3]["payload"]["message"]["content"] == message["content"]


@pytest.mark.asyncio
async def test_paused_delivery_releases_slot_and_projects_interrupted_snapshot(monkeypatch):
    released = []

    async def fake_release(task):
        released.append(task["id"])

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    websocket = _WebSocket()
    delivery = ActorTerminalDelivery(
        _DB(_task("paused"), _message("interrupted")), websocket,
    )

    await delivery.notify(_task("running"), {"outcome": "paused"})

    assert released == ["task-1"]
    payload = websocket.messages[0][3]["payload"]
    assert websocket.messages[0][3]["type"] == "stream_end"
    assert payload["delivery_status"] == "paused"
    assert payload["message"]["status"] == "interrupted"


@pytest.mark.asyncio
async def test_ownership_loss_has_no_delivery_or_slot_release(monkeypatch):
    released = []

    async def fake_release(task):
        released.append(task)

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    websocket = _WebSocket()
    delivery = ActorTerminalDelivery(_DB(_task("completed")), websocket)

    await delivery.notify(_task("running"), {"outcome": "ownership_lost"})

    assert released == []
    assert websocket.messages == []


@pytest.mark.asyncio
async def test_wecom_terminal_releases_slot_and_notifies_web(monkeypatch):
    released = []

    async def fake_release(task):
        released.append(task["id"])

    monkeypatch.setattr(
        "services.conversation_delivery.release_task_slot",
        fake_release,
    )
    task = _task("completed", {"actor": True, "channel": "wecom"})
    websocket = _WebSocket()

    await ActorTerminalDelivery(_DB(task, _message()), websocket).notify(
        _task("running"), {"outcome": "committed"},
    )

    assert released == ["task-1"]
    assert websocket.messages[0][3]["type"] == "message_done"


@pytest.mark.asyncio
async def test_pause_notification_keeps_execution_owner(monkeypatch):
    from unittest.mock import AsyncMock
    release = AsyncMock()
    monkeypatch.setattr("services.conversation_delivery.release_task_slot", release)
    websocket = _WebSocket()
    task = {**_task("paused"), "execution_attempt": 2}
    delivery = ActorTerminalDelivery(_DB(task, _message("interrupted")), websocket)
    await delivery.notify({**task, "execution_attempt": 1}, {"outcome": "paused"})
    assert not websocket.messages
    release.assert_not_awaited()
    await delivery.notify(task, {"outcome": "paused"})
    assert websocket.messages[0][3]["payload"]["execution_attempt"] == 2
