"""Isolated delivery receipts, no network or credentials."""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from services.wecom import app_message_sender as app
from services.wecom.delivery_sender import WecomDeliveryItem, WecomDeliverySender
from services.wecom.ws_client import WecomWSClient

pytestmark = pytest.mark.asyncio
ITEM = WecomDeliveryItem("text:0", "text", "hello")
ROBOT = dict(org_id="org", transport="smart_robot", chatid="target")
APP = dict(org_id="org", transport="app", corp_id="corp", wecom_userid="user")


@pytest.mark.parametrize("code,data,expected", [
    (200, {"errcode": 0}, "accepted"),
    (200, {"errcode": 0, "invaliduser": "user"}, "rejected"),
    (200, {"errcode": 0, "unlicenseduser": "user"}, "rejected"),
    (200, {"errcode": 40003}, "rejected"),
    (200, {"errcode": False}, "unknown"),
    (200, {}, "unknown"),
    (502, {"errcode": 0}, "unknown"),
    (0, {}, "unknown"),
])
async def test_app_receipt(monkeypatch, code, data, expected):
    sender = WecomDeliverySender(object(), MagicMock())
    sender._resolver.get = AsyncMock(side_effect=["123", "fake"])
    monkeypatch.setattr(app, "get_access_token", AsyncMock(return_value="fake"))
    post = AsyncMock(return_value=httpx.Response(code, json=data), side_effect=None if code else TimeoutError())
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await sender.send_receipt(APP, ITEM) == expected
    post.assert_awaited_once()
    assert post.await_args.kwargs["json"]["touser"] == "user"


@pytest.mark.parametrize("user,expected", [("user", "retryable"), ("@all", "rejected"), ("user|other", "rejected")])
async def test_no_send(monkeypatch, user, expected):
    sender = WecomDeliverySender(object(), MagicMock())
    sender._resolver.get = AsyncMock(side_effect=["123", "fake"])
    monkeypatch.setattr(app, "get_access_token", AsyncMock(return_value=None))
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await sender.send_receipt(dict(APP, wecom_userid=user), ITEM) == expected
    post.assert_not_awaited()


@pytest.mark.parametrize("code,expected", [(0, "accepted"), (40003, "rejected")])
async def test_ack_requires_request_socket_and_explicit_code(code, expected):
    client = WecomWSClient("bot", "fake", org_id="org")
    sender = WecomDeliverySender(object(), lambda _: client)
    assert await sender.send_receipt(ROBOT, ITEM) == "retryable"
    client._ws = socket = MagicMock()
    socket.send = AsyncMock()
    client._is_connected = True
    assert await sender.send_receipt(dict(ROBOT, org_id="other"), ITEM) == "rejected"
    job = asyncio.create_task(sender.send_receipt(ROBOT, ITEM))
    await asyncio.sleep(0)
    req = json.loads(socket.send.await_args.args[0])["headers"]["req_id"]
    assert not job.done()
    assert not client._delivery_ack(object(), req, {"errcode": 0})
    assert not client._delivery_ack(socket, "other", {"errcode": 0})
    client._delivery_ack(socket, req, {"errcode": False})
    assert not client._pending_delivery[req][1].done()
    def frame(value):
        return json.dumps({"headers": {"req_id": req}, "errcode": value})
    socket.__aiter__.return_value = [frame(code), frame(0)]
    await client._receive_loop()
    assert await asyncio.wait_for(job, 1) == expected
    assert not client._pending_delivery
    assert not client._delivery_ack(socket, req, {"errcode": 0})


async def test_stream_and_connection_loss_do_not_attest_acceptance():
    client = WecomWSClient("bot", "fake", org_id="org")
    sender = WecomDeliverySender(object(), lambda _: client)
    client._ws = socket = MagicMock()
    socket.send = AsyncMock(side_effect=[None, ConnectionError()])
    client._is_connected = True
    stream = dict(ROBOT, stream_task_id="task", stream_req_id="reused",
                  stream_id="stream", stream_started_at=time.time())
    assert await sender.send_receipt(stream, ITEM) == "unknown"
    assert await sender.send_receipt(ROBOT, ITEM) == "unknown"
    assert not client._pending_delivery
    assert socket.send.await_count == 2


async def test_timeout_discards_waiter_and_cannot_be_revived(monkeypatch):
    client = WecomWSClient("bot", "fake", org_id="org")
    sender = WecomDeliverySender(object(), lambda _: client)
    client._ws = socket = MagicMock()
    socket.send = AsyncMock()
    client._is_connected = True
    original = asyncio.wait_for
    monkeypatch.setattr(asyncio, "wait_for", lambda future, timeout: original(future, timeout=0))
    assert await sender.send_receipt(ROBOT, ITEM) == "unknown"
    req = json.loads(socket.send.await_args.args[0])["headers"]["req_id"]
    assert not client._pending_delivery
    assert not client._delivery_ack(socket, req, {"errcode": 0})
    socket.send.assert_awaited_once()


@pytest.mark.parametrize("text", ["", "说明"])
async def test_stream_worker_sends_media_before_uncertain_end(monkeypatch, text):
    from services.wecom import delivery_worker as worker

    client = WecomWSClient("bot", "fake", org_id="org")
    sender = WecomDeliverySender(object(), lambda _: client)
    client._ws = socket = MagicMock()
    client._is_connected = True
    sent = []

    async def write(raw):
        frame = json.loads(raw)
        sent.append(frame["body"])
        if "stream" not in frame["body"]:
            client._delivery_ack(socket, frame["headers"]["req_id"], {"errcode": 0})

    socket.send = write
    context = dict(ROBOT, stream_task_id="task", stream_req_id="reused",
                   stream_id="stream", stream_started_at=time.time())
    parts = [{"type": "text", "text": text}] if text else []
    parts.extend([{"type": "image", "url": "https://cdn/a.png"},
                  {"type": "video", "url": "https://cdn/b.mp4"}])
    message = {"id": "msg", "content": parts}
    task = {"id": "task", "status": "completed"}
    items = sender.build_items(task, message, context)
    assert items == sender.build_items(task, message, dict(context, stream_started_at=0))
    runner = worker.WecomDeliveryWorker(object(), sender)
    monkeypatch.setattr(worker, "conversation_scope", AsyncMock())
    runner._load_row = AsyncMock(return_value=task)
    runner._load_message = AsyncMock(return_value=message)
    states = {}

    async def record(name, params):
        assert name == "delivery_item_evidence"
        key, state = params["p_item_key"], params["p_state"]
        if state == "reserved":
            if key in states:
                return {"outcome": states[key]}
            return {"outcome": "reserved", "reservation_token": "00000000-0000-0000-0000-000000000001"}
        states[key] = state
        return {"outcome": state}

    runner._rpc = record
    for lease in ("first", "recovered"):
        claim = worker.WecomDeliveryClaim("delivery", "task", "assistant_terminal", lease,
                                         context, frozenset())
        await runner._process(claim)
        assert list(states.values()) == ["accepted", "accepted", "unknown"]
        assert list(states)[-1] == "stream:text"
        assert len(sent) == 3
        assert "a.png" in sent[0]["markdown"]["content"]
        assert "b.mp4" in sent[1]["text"]["content"]
        assert sent[2]["stream"]["finish"]
        assert sent[2]["stream"]["content"] == (text or "本条回复包含媒体，详见单独消息。")
