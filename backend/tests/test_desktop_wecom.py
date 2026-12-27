"""Use only fake company and provider records plus a private Redis instance."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_auth import RedisDesktopLimit, phone_router
from api.routes.wecom_auth import _get_oauth_service, router
from services.desktop_wecom import DesktopWecom
from services.wecom_oauth_service import WecomOAuthService
from tests.test_desktop_phone import ReadOnlyDB
from tests import test_desktop_sessions as session_helpers
from tests.test_desktop_sessions import LOOPBACK, ORG, START, USER, VERIFIER

isolated_redis = session_helpers.isolated_redis
sessions = session_helpers.sessions


@pytest.fixture
def desktop(sessions, monkeypatch):
    db = ReadOnlyDB(None)
    db.rows['organizations'][0]['wecom_corp_id'] = 'company'
    db.rows['wecom_user_mappings'] = [dict(corp_id='company', wecom_userid='staff', user_id=USER)]
    oauth = WecomOAuthService(db)
    oauth.settings = SimpleNamespace(wecom_oauth_redirect_uri='https://example.com/api/auth/wecom/callback')
    oauth.exchange_code = AsyncMock(return_value={'userid': 'staff'})
    monkeypatch.setattr('services.desktop_wecom.OrgConfigResolver.get', lambda _, org, key: 'fake-' + key)
    provider = DesktopWecom(sessions, oauth, public_origin='https://example.com',
                            frame_origins=['http://127.0.0.1:5000'])
    app = FastAPI()
    app.state.desktop_wecom = provider
    app.dependency_overrides[_get_oauth_service] = lambda: oauth
    app.include_router(router, prefix='/api')
    app.include_router(phone_router(
        sessions=sessions, identity=None, sms=None, wecom=provider,
        enforce_limit=RedisDesktopLimit(sessions.redis, dict(qr=4, start=1, result=4, exchange=2, cancel=1)),
    ))
    with TestClient(app, follow_redirects=False) as client:
        yield client, oauth


PREFIX = '/api/desktop/auth/'
CALLBACK = '/api/auth/wecom/callback'


def begin(client, browser=False):
    params = dict(START)
    params.pop('method')
    if browser:
        params.update(method='wecom_browser', redirect_uri=LOOPBACK)
    result = client.post(PREFIX + 'start', json=params).json()
    url = result['authorization_url' if browser else 'qr_page_url']
    page = client.get(url)
    assert page.status_code == 200 and result['attempt_secret'] not in page.text
    assert 'WwLogin' in page.text and 'fake-wecom_agent_secret' not in page.text
    assert 'frame-ancestors http://127.0.0.1:5000' in page.headers['content-security-policy']
    origins = ['https://open.work.weixin.qq.com', 'https://login.work.weixin.qq.com']
    policies = page.headers.get_list('content-security-policy')
    assert len(policies) == 1
    rules = [rule.strip() for rule in policies[0].split(';')]
    assert [rule.split()[1:] for rule in rules if rule.startswith('frame-src ')] == [origins]
    nonce = re.search(r"script-src 'nonce-([^']+)'", policies[0])[1]
    assert page.text.count(f'<script nonce="{nonce}"') == 3
    assert 'e.source!==frame.contentWindow' in page.text
    assert f'!{json.dumps(origins)}.includes(e.origin)' in page.text
    assert page.text.index('e.stopImmediatePropagation()') < page.text.index('wwLogin-1.2.7.js')
    assert client.get(url).status_code == 400
    state = re.search(r'"state": "(xl\.[\w-]+)"', page.text)[1]
    return {k: result[k] for k in ('attempt_id', 'attempt_secret')}, dict(state=state, code='fake')


@pytest.mark.parametrize('browser', [True, False])
def test_callback_and_exchange(desktop, browser):
    client, oauth = desktop
    owner, query = begin(client, browser)
    if not browser:
        assert client.post(PREFIX + 'result', json=owner).json()['status'] == 'pending'
    response = client.get(CALLBACK, params=query)
    assert response.headers['cache-control'] == 'no-store'
    assert client.get(CALLBACK, params=query).status_code == 400
    oauth.exchange_code.assert_awaited_once()
    exchange = dict(client_id=START['client_id'], code_verifier=VERIFIER)
    if browser:
        assert response.status_code == 302
        location = response.headers['location']
        assert location.startswith(LOOPBACK + '?')
        grant = parse_qs(urlsplit(location).query)
        assert grant['state'] == [START['client_state']]
        exchange.update(code=grant['code'][0], redirect_uri=LOOPBACK)
    else:
        assert response.status_code == 200
        grant = client.post(PREFIX + 'result', json=owner).json()
        assert grant['state'] == START['client_state']
        exchange.update(code=grant['code'], attempt_id=owner['attempt_id'])
    tokens = client.post(PREFIX + 'exchange', json=exchange).json()
    assert tokens['org_id'] == ORG and tokens['user_id'] == USER


@pytest.mark.parametrize('cause', ['cancel', 'config', 'no_mapping'])
def test_stale_or_unapproved(desktop, cause):
    client, oauth = desktop
    owner, query = begin(client)
    if cause == 'cancel':
        assert client.post(PREFIX + 'cancel', json=owner).status_code == 200
    elif cause == 'config':
        oauth.db.rows['organizations'][0]['wecom_corp_id'] = 'other'
    else:
        oauth.db.rows['wecom_user_mappings'].clear()
    assert client.get(CALLBACK, params=query).status_code == 400
    if cause != 'no_mapping':
        oauth.exchange_code.assert_not_awaited()
    assert 'code' not in client.post(PREFIX + 'result', json=owner).json()
    limited = client.post(PREFIX + 'start', json=START)
    assert limited.status_code == 429 and int(limited.headers['retry-after']) > 0
