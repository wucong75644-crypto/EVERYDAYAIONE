"""ASGI to real desktop model gateway, with no external services."""
from decimal import Decimal
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_chat import chat_router
from services.desktop_catalog import ChatModel, DesktopCatalog, DESKTOP_CHATS
from services.desktop_inference import bind_inference
from services.desktop_kie_gateway import DesktopGateway
from services.desktop_kie_models import KIE_CHATS
from services.desktop_kie_provider import KieClient
from tests.test_desktop_chat import PATH, QUESTION, TOOLS

HAIKU = 'claude-haiku-5-5'


@pytest.fixture
def system(monkeypatch):
    monkeypatch.setattr("services.circuit_breaker._breakers", {})
    ledger, sessions, legacy = Mock(), Mock(), Mock()
    sessions.access.return_value = 'employee'
    state = dict(deny=False, requests=[], ledger=ledger, legacy=legacy, status=200, cost='0.02')

    def transport(req):
        state['requests'].append(req)
        assert req.url.host == 'api.kie.ai'
        return httpx.Response(state['status'], json=dict(
            type='message', content=[dict(type='text', text='ok')], stop_reason='end_turn',
            credits_consumed=state['cost'], usage=dict(input_tokens=790, output_tokens=198)))

    async def client(self):
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, transport=httpx.MockTransport(transport))
        return self._client

    monkeypatch.setattr(KieClient, '_get_client', client)
    monkeypatch.setattr('services.circuit_breaker.is_provider_available', lambda *_: True)
    models = tuple(ChatModel(k, k, v.context, v.output, tools=v.tools, vision=True)
                   for k, v in KIE_CHATS.items())
    catalog = DesktopCatalog(allow=lambda o, u, m: o == 'company' and not state['deny'],
                             chats=DESKTOP_CHATS + models)
    state['catalog'] = catalog
    app = FastAPI()
    bind_inference(app, sessions=sessions, ledger=ledger, enforce_limit=Mock(), permits=catalog.permits)
    app.include_router(chat_router(catalog=catalog, provider=DesktopGateway(legacy, 'isolated')))
    with TestClient(app, headers={'Authorization': 'Bearer sample', 'X-Org-Id': 'company',
                                  'Idempotency-Key': 'case'}) as client:
        yield client, state


def test_discovery_and_denial(system):
    client, state = system
    assert state['catalog']('company', 'employee')['default_model'] == 'xl-chat'
    entries = {m['id']: m for m in client.get('/api/v1/models').json()['data']}
    for model, spec in KIE_CHATS.items():
        caps = entries[model]['capabilities']
        assert caps['vision'] and not caps['video_input'] and caps['tools'] == spec.tools
    state['deny'] = True
    assert client.post(PATH, json=QUESTION | dict(model=HAIKU)).status_code == 403
    state['ledger'].reserve.assert_not_called()


@pytest.mark.parametrize('stream', [True, False])
def test_gateway_keeps_fractional_charge(system, stream):
    client, state = system
    r = client.post(PATH, json=QUESTION | dict(model=HAIKU, stream=stream, max_tokens=420))
    assert r.status_code == 200 and 'ok' in r.text, r.text
    assert len(state['requests']) == 1
    assert state['ledger'].finish.call_args.args[1] == Decimal('0.02')
    state['legacy'].open_chat.assert_not_called()


@pytest.mark.parametrize('status,cost,expected', [(400, None, 'failed'), (200, None, 'uncertain'),
                                                   (200, '0.0000001', 'uncertain'), (502, None, 'uncertain')])
def test_no_guessing_no_retry(system, status, cost, expected):
    client, state = system
    state.update(status=status, cost=cost)
    assert client.post(PATH, json=QUESTION | dict(model=HAIKU)).status_code in (502, 503)
    getattr(state['ledger'], expected).assert_called_once()
    state['ledger'].finish.assert_not_called()
    assert len(state['requests']) == 1


def test_tool_rejection_before_reserve(system):
    client, state = system
    r = client.post(PATH, json=QUESTION | dict(model='gemini-4-hydrogen', tools=TOOLS))
    assert r.status_code == 400
    state['ledger'].reserve.assert_not_called()


def test_uses_only_kie_circuit(system, monkeypatch):
    from services.adapters.types import ModelProvider

    client, state = system
    breaker = Mock()
    lookup = Mock(return_value=breaker)
    monkeypatch.setattr('services.circuit_breaker.get_breaker', lookup)
    monkeypatch.setattr('services.circuit_breaker.is_provider_available',
                        lambda provider: provider == ModelProvider.KIE)
    assert client.post(PATH, json=QUESTION | dict(model=HAIKU)).status_code == 200
    lookup.assert_called_with(ModelProvider.KIE)
    breaker.record_success.assert_called_once()
    monkeypatch.setattr('services.circuit_breaker.is_provider_available',
                        lambda provider: provider != ModelProvider.KIE)
    assert client.post(PATH, json=QUESTION | dict(model=HAIKU)).status_code == 502
    state['ledger'].failed.assert_called_once()
    assert len(state['requests']) == 1
