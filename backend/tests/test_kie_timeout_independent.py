"""ASGI, real temporary PostgreSQL ledger, and offline KIE transport failures."""
import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from loguru import logger

from services.adapters.kie.client import KieClient
from services.desktop_recovery import DesktopRecovery
from tests.test_desktop_chat import stream_events
from tests.test_desktop_kie_acceptance import CHAT, G, H, S, T, balance, isolated, pool, subject  # noqa: F401


@pytest.mark.parametrize("model,hold", [(H, 13), (S, 161), (G, 159), (T, 118)])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fault,phase", [
    (httpx.ConnectTimeout, "refunded"),
    (httpx.PoolTimeout, "refunded"),
    (httpx.ConnectError, "refunded"),
    (httpx.ReadTimeout, "unknown"),
    (httpx.WriteTimeout, "unknown"),
])
def test_kie_transport_outcome(isolated, pool, subject, monkeypatch, caplog, model, hold, stream, fault, phase):
    client, _, _, _ = isolated
    ledger, employee = subject
    attempts = []
    private = "synthetic-timeout-message"
    marker = "synthetic-transport-detail"

    def fail(request):
        attempts.append(request.url.host)
        raise fault(marker, request=request)

    async def offline(self):
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, transport=httpx.MockTransport(fail))
        return self._client

    monkeypatch.setattr(KieClient, "_get_client", offline)
    key = str(uuid4())
    headers = {"Idempotency-Key": key}
    body = dict(model=model, messages=[dict(role="user", content=private)], max_tokens=420, stream=stream)
    records = []
    sink = logger.add(records.append)
    try:
        first = client.post(CHAT, json=body, headers=headers)
    finally:
        logger.remove(sink)
    order = first.headers["X-Request-Id"]
    if stream:
        assert first.status_code == 200
        assert first.text.count("event: error") == 1 and "[DONE]" not in first.text
        event, = stream_events(first)
        assert event["request_id"] == order
    else:
        assert first.status_code in (502, 503, 504)
        event = first.json()
    assert event["error"]["code"] in ("upstream_error", "upstream_timeout")
    status = ledger.status(employee, order)
    assert status["phase"] == phase
    assert status["actual"] == (0 if phase == "refunded" else None)
    assert ledger.lookup(employee, CHAT, sha256(key.encode()).hexdigest()) == dict(status, request_id=UUID(order))
    expected_balance = 1000 if phase == "refunded" else 1000 - hold
    assert balance(pool, employee) == expected_balance

    duplicate = client.post(CHAT, json=body, headers=headers)
    assert duplicate.status_code == 409
    assert duplicate.headers["X-Request-Id"] == order
    assert duplicate.json()["error"]["code"] == (
        "request_already_completed" if phase == "refunded" else "request_in_progress"
    )
    assert ledger.status(employee, order) == status
    assert balance(pool, employee) == expected_balance
    assert attempts == ["api.kie.ai"]
    output = first.text + duplicate.text + caplog.text + str(status) + "".join(records)
    for value in (private, marker, key):
        assert value not in output


def _age(pool, actor, seconds, *, legacy=False):
    with pool.connection() as conn, conn.transaction():
        conn.execute("SET LOCAL app.access_kind = 'worker'")
        row = conn.execute(
            """UPDATE desktop_inference SET created_at=now()-make_interval(secs=>%s),
               updated_at=now()-make_interval(secs=>%s) WHERE id=%s RETURNING tx_id""",
            (seconds, 360 if seconds < 3600 else 30, actor.request_id),
        ).fetchone()
        assert row is not None
        if legacy:
            conn.execute("UPDATE credit_transactions SET reason='Desktop inference' WHERE id=%s", row)


@pytest.mark.parametrize("phase", ["unknown", "submitting"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_expiry_uses_original_creation_time(pool, subject, phase, legacy):
    ledger, actor = subject
    ledger.reserve(actor, CHAT, "a" * 64, "b" * 64, H, H, 13, None)
    ledger.dispatch(actor)
    if phase == "unknown":
        ledger.uncertain(actor)
    images = AsyncMock()
    worker = DesktopRecovery(ledger, images)
    _age(pool, actor, 3590, legacy=legacy)
    await worker.sweep(300)
    assert ledger.status(actor, actor.request_id)["phase"] == phase
    assert balance(pool, actor) == 87

    # Recent deferral (30s) must not restart the one-hour clock.
    _age(pool, actor, 3600)
    await asyncio.gather(worker.sweep(300), DesktopRecovery(ledger, images).sweep(300))
    status = ledger.status(actor, actor.request_id)
    assert status["phase"] == (phase if legacy else "refunded")
    assert status["actual"] == (None if legacy else 0)
    assert balance(pool, actor) == (87 if legacy else 100)
    with pool.connection() as conn:
        assert conn.execute("SELECT status, amount FROM credit_transactions WHERE task_id=%s",
                            (actor.request_id,)).fetchall() == [("pending" if legacy else "refunded", 13)]
    images.reconcile.assert_not_awaited()
