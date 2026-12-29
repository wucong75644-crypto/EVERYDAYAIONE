"""Exercise both phone methods through the production root, with no external I/O."""
import secrets
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from redis.client import Pipeline
from redis.exceptions import ResponseError

from core.config import get_settings
from core.security import hash_password
from main import server_app
from tests import test_desktop_full_flow as flow
from tests import test_sms_delivery as delivery
from tests.test_desktop_production import COMPANY, ORIGIN

cluster = flow.cluster
database = flow.database
isolated_redis = delivery.isolated_redis
service = delivery.service
store = delivery.store


@pytest.fixture(scope='module')
def employee(database):
    user_id, password = str(uuid4()), 'Qa'+secrets.token_hex(8)
    with database.pool.connection() as conn:
        conn.execute('ALTER TABLE users ADD COLUMN phone text, ADD COLUMN password_hash text')
        conn.execute("INSERT INTO organizations(id,status,max_members) VALUES(%s,'active',10)", (COMPANY,))
        conn.execute("""INSERT INTO users(id,phone,password_hash,nickname,status,credits)
                        VALUES(%s,%s,%s,'employee','active',42)""",
                     (user_id, delivery.PHONE, hash_password(password)))
        conn.execute("INSERT INTO org_members VALUES(%s,%s,'member','active')", (COMPANY, user_id))
    return user_id, password


@pytest.mark.parametrize('method', ['password', 'sms'])
@pytest.mark.parametrize('redis6', [False, True])
def test_mac_phone_login_to_bootstrap(monkeypatch, database, store, service, employee, method, redis6):
    if redis6:
        # Conditional PEXPIRE is unavailable on pre-7 servers. All other operations
        # including WATCH, Lua and transaction execution use the real socket.
        execute = Pipeline.execute_command

        def legacy_command(self, *args, **kwargs):
            if args[0] == 'PEXPIRE' and len(args) > 3:
                raise ResponseError('unsupported conditional expiry')
            return execute(self, *args, **kwargs)

        monkeypatch.setattr(Pipeline, 'execute_command', legacy_command)
    settings = get_settings().model_copy(update=dict(
        app_env='production', frontend_url=ORIGIN, wecom_oauth_redirect_uri=ORIGIN+flow.CALLBACK,
    ))
    monkeypatch.setattr('core.database.get_db', lambda: database)
    monkeypatch.setattr('core.database.get_redis_client', lambda: store)
    monkeypatch.setattr('services.desktop_production.get_sms_service', lambda: service)
    client = TestClient(server_app(settings), follow_redirects=False)
    user, password = employee
    warnings = []
    sink = logger.add(lambda msg: warnings.append(msg.record['message']), level='WARNING')
    try:
        start = dict(flow.START, platform='macos', org_id=COMPANY, method=method)
        attempt = client.post(flow.PREFIX+'start', json=start)
        assert attempt.status_code == 200
        owner = {k: attempt.json()[k] for k in ('attempt_id', 'attempt_secret')}
        phone = dict(owner, phone=delivery.PHONE)
        if method == 'sms':
            assert client.post(flow.PREFIX+'send-code', json=phone).status_code == 200
            service._client.send_sms_with_options.assert_called_once()
            path = flow.PREFIX+'login/phone'
            # Opaque failures may originate from either the attempt or the code.
            # Neither rejection should consume a valid code on the original attempt.
            for stage, rejected in (
                ('attempt', dict(phone, code=delivery.CODE, attempt_secret=secrets.token_urlsafe(32))),
                ('sms_verify', dict(phone, code='987654')),
            ):
                wrong = client.post(path, json=rejected)
                assert wrong.status_code == 400 and wrong.json()['error']['code'] == 'invalid_grant'
                assert wrong.headers['x-request-id'] == wrong.json()['request_id']
                assert store.exists(service._get_redis_key(delivery.PHONE, 'login'))
                rid = wrong.headers['x-request-id']
                expected = [f'Desktop auth | request_id={rid} endpoint=login_phone '
                            f'stage={stage} status=400 kind=rejected']
                if stage == 'sms_verify':
                    expected.insert(0, f'Desktop SMS | request_id={rid} reason=mismatch')
                assert [msg for msg in warnings if rid in msg] == expected
            login = client.post(path, json=dict(phone, code=delivery.CODE))
            assert not store.exists(service._get_redis_key(delivery.PHONE, 'login'))
        else:
            login = client.post(flow.PREFIX+'login/password', json=dict(phone, password=password))
            service._client.send_sms_with_options.assert_not_called()
        assert login.status_code == 200
        grant = login.json()
        assert grant['status'] == 'ready' and grant['state'] == start['client_state']
        assert 0 < store.pttl('xl:desktop:attempt:'+owner['attempt_id']) <= 60_000
        exchange = dict(client_id=start['client_id'], attempt_id=owner['attempt_id'],
                        code=grant['code'], code_verifier=flow.VERIFIER)
        response = client.post(flow.PREFIX+'exchange', json=exchange)
        assert response.status_code == 200
        assert client.post(flow.PREFIX+'exchange', json=exchange).status_code == 400
        tokens = response.json()
        assert tokens['user_id'] == user and tokens['org_id'] == COMPANY
        headers = {'Authorization': 'Bearer '+tokens['access_token'], 'X-Org-Id': COMPANY}
        bootstrap = client.get('/api/desktop/bootstrap', headers=headers)
        assert bootstrap.status_code == 200
        assert bootstrap.json()['user']['id'] == user
        assert bootstrap.json()['credits']['balance'] == 42
    finally:
        logger.remove(sink)
        client.close()
