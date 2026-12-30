"""Private file delivery uses the original worker and synthetic channel responses."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from services.wecom import app_message_sender as app
from services.wecom.delivery_sender import WecomDeliverySender
from services.wecom.delivery_worker import WecomDeliveryWorker
from services.tools import mcp_resource

TARGET = dict(channel="wecom", transport="app", corp_id="corp", org_id="org", wecom_userid="alice", chattype="single")
TASK = dict(id="task", user_id="owner", conversation_id="chat", org_id="org", status="completed")
REF = "mcp-file-" + "c" * 32 + "-" + "d" * 64
STEP = dict(type="tool_step", status="completed", tool_call_id="call", result_files=[dict(ref=REF)])


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [
    ("ok", "accepted"), ("upload_error", "retryable"), ("unknown", "unknown"),
    ("revoked", "rejected"), ("expired", "rejected"), ("remapped", "rejected"),
])
async def test_only_verified_file_bytes_and_exact_target(monkeypatch, case, expected):
    from core import database
    sender = WecomDeliverySender(object(), Mock())
    sender._resolver.get = AsyncMock(side_effect=["123", "fake"])
    worker = WecomDeliveryWorker(object(), sender)
    worker._renew = AsyncMock()
    authorize = AsyncMock(side_effect=[None, PermissionError()] if case == "remapped" else None)
    loader = Mock(side_effect=[mcp_resource.MCPError("MCP_AUTH_FAILED")] if case == "expired" else [
        b"verified", mcp_resource.MCPError("MCP_AUTH_FAILED") if case == "revoked" else b"verified"])
    monkeypatch.setattr(database, "get_db", lambda: "scoped")
    monkeypatch.setattr(mcp_resource, "load_result_file", loader)
    monkeypatch.setattr(app, "get_access_token", AsyncMock(return_value="synthetic"))
    upload = {"errcode": 1} if case == "upload_error" else {"media_id": "media", "type": "file"}
    post = AsyncMock(side_effect=[httpx.Response(200, json=upload),
        TimeoutError() if case == "unknown" else httpx.Response(200, json={"errcode": 0})])
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    item, = sender.build_items(TASK, {"content": [STEP, STEP]}, TARGET)
    assert REF not in item.key
    assert await worker._send_with_lease(SimpleNamespace(target_context=TARGET), item, TASK, authorize) == expected
    assert worker._renew.await_count == authorize.await_count == (1 if case in ("expired", "upload_error") else 2)
    for call in loader.call_args_list:
        assert call.args == ("scoped", REF)
        assert call.kwargs == dict(user_id="owner", task_id="task", org_id="org", conversation_id="chat", call_id="call")
    if case == "expired":
        post.assert_not_awaited()
        return
    first = post.await_args_list[0]
    assert first.args == (app.UPLOAD_MEDIA_URL,)
    assert first.kwargs["files"]["media"] == ("result.txt", b"verified", "text/plain")
    if case in ("ok", "unknown"):
        assert post.await_count == 2
        assert post.await_args.kwargs["json"] == dict(touser="alice", msgtype="file", agentid=123, file={"media_id":"media"})
    else:
        post.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_group_or_legacy_file_fallback():
    sender = WecomDeliverySender(object(), Mock())
    item, = sender.build_items(TASK, {"content": [STEP]}, TARGET)
    assert not await sender.send(TARGET, item)
    assert await sender.send_receipt(TARGET, item) == "rejected"
    for target in (dict(TARGET, chattype="group"), dict(TARGET, transport="smart_robot")):
        assert await sender.send_receipt(target, item, load_file=AsyncMock()) == "rejected"
        assert all(i.kind != "file" for i in sender.build_items(TASK, {"content":[STEP]}, target))
