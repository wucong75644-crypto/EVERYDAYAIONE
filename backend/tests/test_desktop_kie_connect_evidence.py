"""Synthetic single-attempt transport and settlement checks. No outbound sockets."""
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from services.adapters.kie.client import KieClient
from services.desktop_kie_cache import CachePlan
from tests.test_desktop_kie_route import HAIKU, PATH, QUESTION, system  # noqa: F401


class LateFailure(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ConnectTimeout("synthetic post-response error")
        yield b""


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure,stage,released,status", [
    (httpx.ConnectTimeout, "connect", True, 504),
    (httpx.PoolTimeout, "connect", True, 504),
    (httpx.ConnectError, "connect", True, 502),
    (httpx.ReadTimeout, "connect", False, 504),
    (httpx.WriteTimeout, "connect", False, 504),
    (httpx.ConnectTimeout, "http11.send_request_headers.started", False, 504),
    (httpx.ConnectError, "http2.send_request_body.started", False, 502),
    (httpx.PoolTimeout, "http11.receive_response_headers.started", False, 504),
    (httpx.ConnectTimeout, "response", False, 504),
    (httpx.ProxyError, "connect", False, 502),
])
def test_kie_boundary_and_cache_lease(system, monkeypatch, stream, failure, stage, released, status):
    client, state = system
    ticket = Mock(enabled=True, abandon=AsyncMock())
    monkeypatch.setattr("services.desktop_kie_cache.plan_cache",
                        AsyncMock(return_value=CachePlan("", ticket)))
    monkeypatch.setattr(CachePlan, "mark", lambda *_: True)
    logs = Mock()
    monkeypatch.setattr("services.desktop_kie_provider.logger", logs)
    attempts = []

    async def network(request):
        attempts.append(request.extensions["timeout"])
        if stage == "response":
            return httpx.Response(200, stream=LateFailure())
        if stage != "connect":
            await request.extensions["trace"](stage, {})
        raise failure("secret payload must not appear in logs", request=request)

    async def offline(self):
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, transport=httpx.MockTransport(network))
        return self._client

    monkeypatch.setattr(KieClient, "_get_client", offline)
    response = client.post(PATH, json=QUESTION | dict(model=HAIKU, stream=stream))
    assert response.status_code == (200 if stream else status)
    assert ("upstream_timeout" if status == 504 else "upstream_error") in response.text
    assert attempts == [dict(connect=15.0, read=300.0, write=10.0, pool=5.0)]
    logs.warning.assert_called_once()
    assert "secret payload" not in str(logs.warning.call_args) + response.text
    assert logs.warning.call_args.args[-1] == released
    assert ticket.abandon.await_count == int(released)
    assert state["ledger"].failed.call_count == int(released)
    assert state["ledger"].uncertain.call_count == int(not released)
    state["ledger"].finish.assert_not_called()
