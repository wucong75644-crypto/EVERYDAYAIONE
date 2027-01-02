"""HTTP → 模型网关 → 临时 PostgreSQL，供应商只用内存传输。"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_chat import chat_router
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.desktop_catalog import DesktopCatalog
from services.desktop_inference import bind_inference
from services.model_gateway import ModelGateway
from tests import test_desktop_ledger as pg
from tests.test_desktop_chat import CHAT, MODEL, PATH, QUESTION, USAGE, Data, part

pool = pg.pool
subject = pg.subject


@pytest.fixture
def api(monkeypatch, subject):
    ledger, actor = subject
    monkeypatch.setattr(
        "services.circuit_breaker.is_provider_available", lambda *_: True
    )
    monkeypatch.setattr("services.circuit_breaker.get_breaker", Mock())
    state = SimpleNamespace(calls=[], allowed=True)

    def transport(request):
        state.calls.append(json.loads(request.content))
        events = [
            part(content="完成"),
            part("stop"),
            {"choices": [], "usage": USAGE},
            "[DONE]",
        ]
        return httpx.Response(200, stream=Data(events))

    def adapter(model, **kw):
        assert kw["org_id"] == actor.org_id and model == MODEL
        obj = DashScopeChatAdapter("mock", model, session_cache_enabled=False)
        obj._client = httpx.AsyncClient(
            base_url="https://invalid.example/",
            transport=httpx.MockTransport(transport),
        )
        return obj

    catalog = DesktopCatalog(
        allow=lambda org, user, model: state.allowed
        and (org, user, model) == (actor.org_id, actor.user_id, MODEL),
        chats=[CHAT],
    )
    app = FastAPI()
    # 故意模拟过期的会话授权，验证数据库拒绝已禁用员工。
    sessions = Mock()
    sessions.access.return_value = actor.user_id
    bind_inference(
        app,
        sessions=sessions,
        ledger=ledger,
        enforce_limit=Mock(),
        permits=catalog.permits,
    )
    gateway = ModelGateway(adapter_factory=adapter, event_publisher=Mock())
    app.include_router(chat_router(catalog=catalog, provider=gateway))
    headers = {
        "Authorization": "Bearer sample",
        "X-Org-Id": actor.org_id,
        "Idempotency-Key": "round-1",
    }
    with TestClient(app, headers=headers) as state.client:
        yield state


@pytest.mark.parametrize("stream", [True, False])
def test_repeated_chat_bills_once(api, subject, pool, stream):
    ledger, actor = subject
    body = QUESTION | dict(max_completion_tokens=30000, stream=stream)
    result = api.client.post(PATH, json=body)
    assert result.status_code == 200, result.text
    assert "完成" in result.text
    rid = result.headers["X-Request-Id"]
    for data, code in [
        (body, "request_already_completed"),
        (body | dict(stream=not stream), "idempotency_conflict"),
    ]:
        replay = api.client.post(PATH, json=data)
        assert replay.status_code == 409
        assert replay.json()["error"]["code"] == code
        assert replay.headers["X-Request-Id"] == rid
    # Missing read counters: bill the verified output only (2.057143 points).
    assert len(api.calls) == 1 and api.calls[0]['model'] == 'qwen4-35b-a3b'
    assert pg.balance(pool, actor) == 98
    now = datetime.now(timezone.utc)
    rows = ledger.usage(actor, now - timedelta(minutes=5), now)
    assert len(rows) == 1
    assert rows[0]["credits"] == 2 and rows[0]["tokens"] == USAGE["total_tokens"]
    with pool.connection() as conn:
        assert conn.execute(
            "SELECT change_amount,balance_after FROM credits_history WHERE related_id=%s",
            (rid,),
        ).fetchall() == [(-2, 98)]


def test_permission_rechecked_before_dispatch(api, subject, pool):
    _, actor = subject
    assert api.client.get("/api/v1/models").json()["data"]
    api.allowed = False
    assert api.client.post(PATH, json=QUESTION).status_code == 403
    api.allowed = True
    with pool.connection() as conn:
        conn.execute("UPDATE users SET status='disabled' WHERE id=%s", (actor.user_id,))
    assert api.client.post(PATH, json=QUESTION).status_code == 403
    assert not api.calls and pg.balance(pool, actor) == 100
