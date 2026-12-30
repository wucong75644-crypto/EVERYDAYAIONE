from unittest.mock import AsyncMock
import pytest
from services.websocket_manager import Connection, WebSocketManager


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr("services.websocket_manager._can_deliver_task", lambda *_: True)
    manager = WebSocketManager()
    manager._publish = AsyncMock()
    manager.send_to_connection = AsyncMock(return_value=True)
    for key, user, org in (("self", "u", None), ("team", "u", "o"), ("other", "v", "o")):
        conn = Connection(AsyncMock(), user, key, org)
        manager._connections.setdefault(user, {})[key] = conn
        manager._conn_index[key] = conn
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize("org,expected", [(None, "self"), ("o", "team")])
@pytest.mark.parametrize("subscriptions", [(), ("other",), ("other", "team", "self")])
async def test_subscription_is_not_authorization(manager, org, expected, subscriptions):
    for key in subscriptions:
        await manager.subscribe_task(key, "t")
    await manager.send_to_task_or_user("t", "u", {"type": "stream_end"}, org_id=org)
    manager.send_to_connection.assert_awaited_once_with(expected, {"type": "stream_end"})


@pytest.mark.asyncio
async def test_personal_task_via_redis_does_not_reach_org(manager):
    await manager._deliver_from_redis({"target_type": "user", "target_id": "u",
                                       "task_id": "t", "org_id": None, "message": {"type": "stream_end"}})
    manager.send_to_connection.assert_awaited_once_with("self", {"type": "stream_end"})


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["user", "task"])
async def test_missing_owner_never_broadcasts(manager, target):
    await manager.subscribe_task("other", "t")
    await manager._deliver_from_redis({"target_type": target, "target_id": "u" if target == "user" else "t",
                                       "task_id": "t", "message": {"type":"stream_end"}})
    manager.send_to_connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoked_drops_even_authoritative_pause(manager, monkeypatch):
    await manager.subscribe_task("team", "t")
    await manager.mark_cancelled_gate("t", "o")
    monkeypatch.setattr("services.websocket_manager._can_deliver_task", lambda *_: False)
    message = {"type": "stream_end", "payload": {"delivery_status": "paused"}}
    await manager.send_to_task_or_user("t", "u", message, org_id="o")
    await manager._deliver_from_redis({"target_type":"user", "target_id":"u", "task_id":"t",
                                       "org_id":"o", "message":message})
    manager.send_to_connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_only_task_with_no_eligible_subscription(manager):
    await manager.subscribe_task("other", "t")
    await manager.send_to_task_subscribers("t", {"type":"message_chunk"}, user_id="u", org_id="o")
    manager.send_to_connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_legacy_org_cannot_fall_back_to_personal(monkeypatch):
    from api.routes import ws
    socket = AsyncMock()
    monkeypatch.setattr(ws, "get_user_from_token", AsyncMock(return_value=("u", "")))
    monkeypatch.setattr(ws, "get_db", lambda: 1 / 0)
    await ws.websocket_endpoint(socket, ticket=None, token="legacy", org_id="o")
    socket.close.assert_awaited_once()
    socket.accept.assert_not_awaited()
