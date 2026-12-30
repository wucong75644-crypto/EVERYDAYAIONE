"""Exercise desktop wiring, gateway and real integer ledger with offline HTTP fixtures."""
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_chat import chat_router
from services import desktop_production as prod
from services.adapters.kie.client import KieClient
from services.desktop_catalog import DesktopCatalog
from services.desktop_inference import bind_inference
from tests.test_desktop_ledger import balance, pool, subject

CHAT = '/api/v1/chat/completions'
H, T, G, S = 'claude-haiku-5-5', 'gpt-6-1-terra', 'gemini-4-hydrogen', 'claude-sonnet-5-6'


@pytest.fixture
def isolated(pool, subject, monkeypatch):
    ledger, employee = subject
    with pool.connection() as conn:
        conn.execute('UPDATE users SET credits=1000 WHERE id=%s', (employee.user_id,))
    sent = []
    replies = []

    def respond(request):
        assert request.url.host == 'api.kie.ai'
        sent.append((request.url.path, json.loads(request.content)))
        status, reply = replies.pop(0)
        return httpx.Response(status, json=reply)

    async def offline(self):
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, transport=httpx.MockTransport(respond))
        return self._client

    monkeypatch.setattr(KieClient, '_get_client', offline)
    monkeypatch.setattr("services.circuit_breaker._breakers", {})
    monkeypatch.setattr(prod, 'COMPANY', employee.org_id)
    monkeypatch.setattr(prod, '_DesktopDatabase', lambda: SimpleNamespace(pool=pool))
    monkeypatch.setattr(prod.database, 'get_redis_client', Mock())
    monkeypatch.setattr(prod, 'get_sms_service', Mock())
    monkeypatch.setattr(prod, 'build_desktop', lambda **kw: kw)
    settings = SimpleNamespace(is_production=True, wecom_oauth_redirect_uri=None,
                               kie_api_key='mock', kie_base_url='https://api.kie.ai/v1',
                               desktop_kie_chat_enabled=True, dashscope_api_key='mock',
                               oss_endpoint=None, oss_bucket_name=None, oss_access_key_id=None, oss_access_key_secret=None)
    services = prod.build_production(settings)
    catalog = DesktopCatalog(chats=services['chat_models'], allow=services['enterprise_grant'])
    app = FastAPI()
    sessions = Mock()
    sessions.access.return_value = employee.user_id
    bind_inference(app, sessions=sessions, ledger=ledger, enforce_limit=Mock(), permits=catalog.permits)
    app.include_router(chat_router(catalog=catalog, provider=services['chat']))
    with TestClient(app, headers={'Authorization': 'Bearer synthetic', 'X-Org-Id': employee.org_id}) as client:
        yield client, replies, sent, catalog


def test_four_model_costs_cross_integer_once(isolated, pool, subject):
    client, replies, sent, catalog = isolated
    ledger, employee = subject
    assert catalog(employee.org_id, employee.user_id)['default_model'] == 'xl-chat'
    assert not client.get('/api/v1/models', headers={'X-Org-Id': str(uuid4())}).json()['data']
    entries = {entry['id']: entry['capabilities'] for entry in client.get('/api/v1/models').json()['data']}
    assert entries[H]['tools'] and entries[S]['tools'] and entries[T]['tools']
    assert entries[G]['tools'] is False
    usage = dict(input_tokens=201, output_tokens=10)
    claude = dict(type='message', usage=usage, stop_reason='end_turn', content=[dict(type='text', text='ok')])
    terra = dict(status='completed', usage=usage, output=[dict(type='message', content=[dict(type='output_text', text='ok')])])
    gemini = dict(choices=[dict(message=dict(content='ok'), finish_reason='stop')],
                  usage=dict(prompt_tokens=201, completion_tokens=10))
    for index, (model, response, cost, carry, debit) in enumerate([
            (H, claude, '0.02', 20000, 0), (S, claude, '0.01', 30000, 0),
            (T, terra, '0.960001', 990001, 0), (G, gemini, '0.01', 1, 1)]):
        replies.append((200, dict(response, credits_consumed=cost)))
        headers = {'Idempotency-Key': str(uuid4())}
        request = dict(model=model, messages=[dict(role='user', content='say ok')], max_tokens=420)
        r = client.post(CHAT, headers=headers, json=request)
        assert r.status_code == 200, (model, r.text, len(sent))
        assert r.json()['choices'][0]['message']['content'] == 'ok'
        status = ledger.status(employee, r.headers['X-Request-Id'])
        assert status['phase'] == 'confirmed' and status['actual'] == debit
        assert status['usage']['kie_carry_micros'] == carry
        assert client.post(CHAT, headers=headers, json=request).status_code == 409
        assert len(sent) == index + 1
        assert balance(pool, employee) == 1000 - debit
    assert not replies


@pytest.mark.parametrize('code,phase', [(400, 'refunded'), (503, 'unknown'), (200, 'unknown')])
def test_rejection_vs_uncertain_dispatch(isolated, pool, subject, code, phase):
    client, replies, sent, _ = isolated
    ledger, employee = subject
    replies.append((code, {}))
    request = dict(model=H, messages=[dict(role='user', content='test')], max_tokens=420)
    headers = {'Idempotency-Key': str(uuid4())}
    result = client.post(CHAT, json=request, headers=headers)
    assert result.status_code == 502
    assert ledger.status(employee, result.headers['X-Request-Id'])['phase'] == phase
    assert client.post(CHAT, json=request, headers=headers).status_code == 409
    assert len(sent) == 1
    assert balance(pool, employee) == (1000 if phase == 'refunded' else 987)


def test_insufficient_balance_never_sends(isolated, pool, subject):
    client, _, sent, _ = isolated
    _, employee = subject
    with pool.connection() as conn:
        conn.execute('UPDATE users SET credits=1 WHERE id=%s', (employee.user_id,))
    for model in (H, T, G, S):
        reply = client.post(CHAT, headers={'Idempotency-Key': str(uuid4())}, json={
            'model': model, 'messages': [dict(role='user', content='ok')], 'max_tokens': 420})
        assert reply.status_code == 402
    assert not sent
    assert balance(pool, employee) == 1
