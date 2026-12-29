"""Isolated desktop & browser HTTP round trips with real storage, no app lifespan."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from api.routes.desktop import build_desktop
from api.routes.wecom_auth import _get_oauth_service
from core.local_db import LocalDBClient
from main import create_app
from tests import test_desktop_admission, test_sms_delivery
from tests.test_desktop_chat import CHAT
from tests.test_desktop_sessions import LOOPBACK, START, VERIFIER

cluster = test_desktop_admission.cluster
isolated_redis = test_sms_delivery.isolated_redis
PREFIX = '/api/desktop/auth/'
ORIGIN = 'https://everydayai.com.cn'
CALLBACK = '/api/auth/wecom/callback'
ACTIONS = ('start send verify result exchange refresh cancel qr logout bootstrap usage '
           '/api/v1/models /api/v1/chat/completions /api/v1/images/generations '
           '/api/v1/images/{request_id} /api/desktop/requests/lookup '
           '/api/v1/images/edits /api/desktop/requests/{request_id}').split()


@pytest.fixture(scope='module')
def database(cluster):
    with psycopg.connect(**cluster) as c:
        c.execute("""ALTER ROLE everydayai LOGIN;
            SET LOCAL ROLE everydayai;
            ALTER TABLE organizations ADD COLUMN name text DEFAULT 'Example';
            CREATE TABLE user_subscriptions(user_id uuid, model_id text, subscribed_at timestamptz);
        """)
    db = LocalDBClient(make_conninfo(**(cluster | dict(user='everydayai'))))
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize('platform,browser', [('macos', False), ('windows', False), ('macos', True)])
def test_approved_first_login_and_revocation(cluster, database, isolated_redis, monkeypatch, platform, browser):
    org, corp = str(uuid4()), str(uuid4())
    isolated_redis.flushdb()
    with psycopg.connect(**cluster) as c:
        c.execute('INSERT INTO organizations(id,wecom_corp_id,status,max_members) VALUES(%s,%s,\'active\',5)',
                  (org, corp))
        c.execute("""INSERT INTO desktop_wecom_admissions
            VALUES (%s,%s,'staff','approval',now(),now(),NULL,NULL)""", (org, corp))

    deps = build_desktop(db=database, redis=isolated_redis, enabled_orgs=[org],
                         public_origin=ORIGIN, model_base_url=ORIGIN+'/api/v1',
                         frame_origins=[ORIGIN], quotas=dict.fromkeys(ACTIONS, 12),
                         access_seconds=60, family_seconds=600, price_version='test',
                         enterprise_grant=lambda o, u, m: o == org and m == CHAT.model_id,
                         chat_models=[CHAT], chat=Mock(), images=Mock(), sms=Mock())
    oauth = deps.wecom.oauth
    oauth.settings = SimpleNamespace(wecom_oauth_redirect_uri=ORIGIN+CALLBACK)
    oauth.exchange_code = AsyncMock(return_value={'userid': 'staff'})
    monkeypatch.setattr('services.desktop_wecom.OrgConfigResolver.get', lambda _, o, k: 'fake-' + k)
    app = create_app(desktop=deps)
    app.dependency_overrides[_get_oauth_service] = lambda: oauth
    client = TestClient(app, follow_redirects=False)
    try:
        start = dict(START, org_id=org, platform=platform)
        if browser:
            start.update(method='wecom_browser', redirect_uri=LOOPBACK)
        attempt = client.post(PREFIX+'start', json=start).json()
        page = client.get(attempt['authorization_url' if browser else 'qr_page_url'])
        assert page.status_code == 200 and attempt['attempt_secret'] not in page.text
        parents = ORIGIN if browser else ORIGIN + ' http://127.0.0.1:18797'
        assert f'frame-ancestors {parents};' in page.headers['content-security-policy']
        state = re.search(r'"state": "(xl\.[\w-]+)"', page.text)[1]
        response = client.get(CALLBACK, params=dict(code='fake', state=state))
        assert response.headers['cache-control'] == 'no-store'
        if browser:
            assert response.headers['x-frame-options'] == 'SAMEORIGIN'
            assert '18797' not in response.headers['content-security-policy']
        else:
            assert 'x-frame-options' not in response.headers
            assert response.headers.get_list('content-security-policy') == [
                "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors " + parents + ";"
            ]
            replay = client.get(CALLBACK, params=dict(code='fake', state=state))
            assert replay.status_code == 400 and replay.headers['x-frame-options'] == 'SAMEORIGIN'
            assert '18797' not in replay.headers['content-security-policy']
        exchange = dict(client_id=start['client_id'], code_verifier=VERIFIER)
        if browser:
            assert response.status_code == 302
            location = response.headers['location']
            assert location.startswith(LOOPBACK+'?')
            grant = parse_qs(urlsplit(location).query)
            assert grant['state'] == [start['client_state']]
            exchange.update(code=grant['code'][0], redirect_uri=LOOPBACK)
        else:
            assert response.status_code == 200
            owner = {key: attempt[key] for key in ('attempt_id', 'attempt_secret')}
            grant = client.post(PREFIX+'result', json=owner).json()
            assert grant['state'] == start['client_state']
            exchange.update(code=grant['code'], attempt_id=owner['attempt_id'])
        tokens = client.post(PREFIX+'exchange', json=exchange).json()
        assert tokens['org_id'] == org
        assert client.post(PREFIX+'exchange', json=exchange).status_code == 400
        headers = {'Authorization': 'Bearer '+tokens['access_token'], 'X-Org-Id': org}
        endpoint = '/api/desktop/bootstrap'
        bootstrap = client.get(endpoint, headers=headers).json()
        assert bootstrap['user']['id'] == tokens['user_id']
        assert not bootstrap['capabilities']['chat']
        assert client.get(endpoint, headers=headers | {'X-Org-Id': str(uuid4())}).status_code == 403
        with psycopg.connect(**cluster) as c:
            c.execute('INSERT INTO user_subscriptions VALUES (%s,%s,now())', (tokens['user_id'], CHAT.model_id))
        assert client.get(endpoint, headers=headers).json()['default_model'] == CHAT.alias
        assert [m['id'] for m in client.get('/api/v1/models', headers=headers).json()['data']] == [CHAT.alias]
        with psycopg.connect(**cluster) as c:
            c.execute("UPDATE org_members SET status='disabled' WHERE org_id=%s", (org,))
        assert client.get(endpoint, headers=headers).status_code == 403
        assert client.get('/api/v1/models', headers=headers).status_code == 403
        oauth.exchange_code.assert_awaited_once()
    finally:
        client.close()
