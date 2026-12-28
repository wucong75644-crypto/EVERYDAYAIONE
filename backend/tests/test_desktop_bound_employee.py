"""Full callback for an existing employee. Only the external HTTP responses are synthetic."""
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import psycopg
import pytest
from redis.asyncio import Redis

from core.config import get_settings
from core.crypto import aes_encrypt, generate_encrypt_key
from core.database import get_db
from core.redis import RedisClient
from main import server_app
from services.desktop_sessions import Forbidden
from services.desktop_wecom import DesktopAdmission
from services.org.config_resolver import OrgConfigResolver
from tests.test_desktop_admission import LOCK_CHANGE, LOCK_ROLLBACK
from tests import test_desktop_full_flow as flow
from tests.test_desktop_production import COMPANY, ORIGIN

cluster = flow.cluster
database = flow.database
isolated_redis = flow.isolated_redis
ALIASES = ('everydayai-image-sunburst',)
VIDEOS = ('everydayai-wan-3', 'everydayai-kling-4')


@pytest.fixture(scope="module")
def employee(database):
    key = generate_encrypt_key()
    user = str(uuid4())
    with database.pool.connection() as c:
        c.execute('ALTER TABLE organizations ADD COLUMN encrypt_key text')
        c.execute('CREATE TABLE org_configs(org_id uuid, config_key text, config_value_encrypted text)')
        c.execute("""INSERT INTO organizations(id,wecom_corp_id,status,max_members,encrypt_key)
                     VALUES(%s,'corp','active',1,%s)""", (COMPANY, key))
        for name in ('wecom_agent_id', 'wecom_agent_secret'):
            c.execute('INSERT INTO org_configs VALUES (%s,%s,%s)', (COMPANY, name, aes_encrypt('qa-'+name, key)))
        c.execute("INSERT INTO users(id,nickname,status,credits) VALUES(%s,'employee','active',37)", (user,))
        c.execute("INSERT INTO org_members VALUES(%s,%s,'member','active')", (COMPANY, user))
        c.execute("""INSERT INTO wecom_user_mappings(org_id,user_id,corp_id,wecom_userid,channel)
                     VALUES(%s,%s,'corp','existing','oauth')""", (COMPANY, user))
    return user


@pytest.mark.asyncio
async def test_bound_employee_callback_models(monkeypatch, employee, database, isolated_redis, cluster):
    settings = get_settings().model_copy(update=dict(
        app_env='production', frontend_url=ORIGIN, wecom_oauth_redirect_uri=ORIGIN+flow.CALLBACK,
        kie_api_key='qa', dashscope_api_key='qa', oss_bucket_name='test-bucket',
        oss_access_key_id='qa', oss_access_key_secret='qa', oss_endpoint='https://oss.example.invalid',
    ))
    isolated_redis.flushdb()
    monkeypatch.setattr('core.database.get_db', lambda: database)
    monkeypatch.setattr('core.database.get_redis_client', lambda: isolated_redis)
    monkeypatch.setattr('services.wecom_oauth_service.get_settings', lambda: settings)
    monkeypatch.setattr(OrgConfigResolver, '_org_key_cache', {})
    calls = []

    async def provider(self, request):
        assert request.url.host == 'qyapi.weixin.qq.com'
        calls.append(request.url.path)
        if request.url.path == '/cgi-bin/gettoken':
            assert request.url.params['corpid'] == 'corp'
            assert request.url.params['corpsecret'] == 'qa-wecom_agent_secret'
            return httpx.Response(200, json={'errcode': 0, 'access_token': 'qa-token', 'expires_in': 7200})
        assert request.url.path == '/cgi-bin/auth/getuserinfo'
        assert request.url.params['access_token'] == 'qa-token'
        assert request.url.params['code'] in ('qa-code', 'qa-disabled')
        return httpx.Response(200, json={'errcode': 0, 'userid': 'existing'})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', provider)
    monkeypatch.setattr('services.desktop_catalog.video_available', lambda: True)
    app = server_app(settings)
    app.dependency_overrides[get_db] = lambda: database
    path = isolated_redis.connection_pool.connection_kwargs['path']
    async with Redis(unix_socket_path=path, decode_responses=True) as cache, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        monkeypatch.setattr(RedisClient, '_instance', cache)
        start = dict(flow.START, platform='macos', org_id=COMPANY)
        attempt = (await client.post(flow.PREFIX+'start', json=start)).json()
        page = await client.get(attempt['qr_page_url'])
        state = re.search(r'"state": "(xl\.[\w-]+)"', page.text)[1]
        params = dict(state=state, code='qa-code')
        with psycopg.connect(**cluster) as reader:
            reader.execute("SELECT id FROM organizations WHERE id=%s FOR SHARE", (COMPANY,))
            callback = await client.get(flow.CALLBACK, params=params)
        assert callback.status_code == 200
        assert re.fullmatch('[0-9a-f]{32}', callback.headers['x-request-id'])
        replay = await client.get(flow.CALLBACK, params=params)
        assert replay.status_code == 400 and replay.headers['x-error-code'] == 'wecom_state_invalid'
        assert replay.headers['x-request-id'] in replay.text
        assert replay.headers['x-request-id'] != callback.headers['x-request-id']
        assert state not in replay.text and params['code'] not in replay.text
        assert calls == ['/cgi-bin/gettoken', '/cgi-bin/auth/getuserinfo']
        owner = {k: attempt[k] for k in ('attempt_id', 'attempt_secret')}
        grant = (await client.post(flow.PREFIX+'result', json=owner)).json()
        assert grant['state'] == start['client_state']
        exchange = dict(client_id=start['client_id'], code_verifier=flow.VERIFIER,
                        code=grant['code'], attempt_id=owner['attempt_id'])
        tokens = (await client.post(flow.PREFIX+'exchange', json=exchange)).json()
        assert tokens['user_id'] == employee and tokens['org_id'] == COMPANY
        headers = {'Authorization': 'Bearer '+tokens['access_token'], 'X-Org-Id': COMPANY}

        async def bootstrap():
            return (await client.get('/api/desktop/bootstrap', headers=headers)).json()

        async def catalog():
            return (await client.get('/api/v1/models', headers=headers)).json()['data']

        initial = await bootstrap()
        assert initial['user']['id'] == employee and initial['credits']['balance'] == 37
        assert initial['default_model'] == 'xl-chat'
        assert [item['id'] for item in await catalog()] == [
            'xl-chat', 'qwen4-max', 'deepseek-v4-pro', 'kimi-k2.5', *ALIASES, *VIDEOS,
        ]
        with database.pool.connection() as c:
            for model in ['qwen3.8-flash'] + [f'gpt-image-2-5-{v}-{mode}' for v in ('flare', 'sunburst')
                                             for mode in ('text-to-image', 'image-to-image')]:
                c.execute('INSERT INTO user_subscriptions VALUES(%s,%s,now())', (employee, model))
        updated = await bootstrap()
        assert updated['default_model'] == 'xl-chat'
        assert all(updated['capabilities'][k] for k in ('chat', 'image_generation', 'image_edit'))
        modes = {m['id']: m['capabilities'] for m in await catalog()}
        assert set(modes) == {'xl-chat', 'qwen4-max', 'deepseek-v4-pro', 'kimi-k2.5', *ALIASES, *VIDEOS}
        assert updated['capabilities']['video_generation']
        assert all(modes[alias] == dict(type='video', quote_required=True) for alias in VIDEOS)
        monkeypatch.setattr('services.desktop_catalog.video_available', lambda: False)
        assert not (await bootstrap())['capabilities']['video_generation']
        assert not set(VIDEOS).intersection(item['id'] for item in await catalog())
        for alias in ALIASES:
            assert modes[alias]['generation'] and modes[alias]['edit']
        # Even a personal Flare subscription must not allow direct requests.
        for alias in ('everydayai-image-flare', 'gpt-image-2-5-flare-text-to-image'):
            denied = await client.post(
                '/api/v1/images/generations', json={'model': alias, 'prompt': 'test'},
                headers={**headers, 'Idempotency-Key': str(uuid4())},
            )
            assert denied.status_code == 403 and denied.json()['error']['code'] == 'model_forbidden'
        with database.pool.connection() as c:
            assert c.execute("SELECT count(*) FROM org_members WHERE org_id=%s",
                             (COMPANY,)).fetchone()['count'] == 1
            assert c.execute('SELECT count(*) FROM credits_history WHERE org_id=%s',
                             (COMPANY,)).fetchone()['count'] == 0
            c.execute("UPDATE org_members SET status='disabled' WHERE user_id=%s", (employee,))
        for endpoint in ('/api/desktop/bootstrap', '/api/v1/models'):
            assert (await client.get(endpoint, headers=headers)).status_code == 403

        # A fresh scan after the local membership was disabled must not issue a grant,
        # even if the cached provider token and external identity remain valid.
        retry = (await client.post(flow.PREFIX+'start', json=start)).json()
        page = await client.get(retry['qr_page_url'])
        state = re.search(r'"state": "(xl\.[\w-]+)"', page.text)[1]
        denied = await client.get(flow.CALLBACK, params=dict(state=state, code='qa-disabled'))
        assert denied.status_code == 400 and denied.headers['x-error-code'] == 'wecom_admission_denied'
        assert denied.headers['x-request-id'] in denied.text and state not in denied.text
        owner = {k: retry[k] for k in ('attempt_id', 'attempt_secret')}
        assert (await client.post(flow.PREFIX+'result', json=owner)).json() == {'status': 'pending'}
        assert (await client.post(flow.PREFIX+'cancel', json=owner)).status_code == 200
        assert calls.count('/cgi-bin/gettoken') == 1
        assert calls.count('/cgi-bin/auth/getuserinfo') == 2


@pytest.fixture
def admission_case(cluster, database):
    org, corp, user = (str(uuid4()) for _ in range(3))
    attempt = uuid4().hex
    digest = hashlib.sha256(attempt.encode()).hexdigest()
    with psycopg.connect(**cluster) as c:
        c.execute("""INSERT INTO organizations(id,wecom_corp_id,status,max_members)
                     VALUES(%s,%s,'active',2)""", (org, corp))
        c.execute("INSERT INTO users(id,status) VALUES(%s,'active')", (user,))
        c.execute("INSERT INTO org_members VALUES(%s,%s,'member','active')", (org, user))
        c.execute("""INSERT INTO wecom_user_mappings(org_id,user_id,corp_id,wecom_userid)
                     VALUES(%s,%s,%s,'known')""", (org, user, corp))
        c.execute("""INSERT INTO desktop_attempts(attempt_hash,org_id,expires_at)
                     VALUES(%s,%s,now()+interval '5 minutes')""", (digest, org))
        c.execute("""INSERT INTO desktop_wecom_admissions
                     VALUES(%s,%s,'new','test',now(),now(),NULL,NULL)""", (org, corp))

    def admit(userid='known'):
        return DesktopAdmission(database).provision_if_eligible(
            org_id=org, corp_id=corp, userid=userid, attempt_id=attempt)

    return org, user, admit


@pytest.mark.parametrize('lock', ['foreign_key', 'shared_reader'])
def test_known_employee_lock_before_after_401(admission_case, cluster, lock):
    org, user, admit = admission_case
    with psycopg.connect(**cluster, autocommit=True) as admin, psycopg.connect(**cluster) as reader:
        if lock == 'foreign_key':
            # The check triggered by this INSERT holds a real FOR KEY SHARE on the parent.
            reader.execute("INSERT INTO desktop_wecom_admissions VALUES"
                           " (%s,'test','reader','approval',now(),now(),NULL,NULL)", (org,))
        else:
            reader.execute('SELECT id FROM organizations WHERE id=%s FOR SHARE', (org,))
        with admin.transaction():
            admin.execute(LOCK_ROLLBACK.read_text())
        try:
            with pytest.raises(psycopg.errors.LockNotAvailable) as exc:
                admit()
            assert 'organizations' in exc.value.diag.context
        finally:
            with admin.transaction():
                admin.execute(LOCK_CHANGE.read_text())
        assert admit() == user


@pytest.mark.parametrize('change', ['new_member', 'disable_org', 'disable_member'])
def test_admission_still_waits_for_safety_checks(admission_case, cluster, change):
    org, user, admit = admission_case
    with psycopg.connect(**cluster, autocommit=True) as control, ThreadPoolExecutor(1) as executor:
        with control.transaction():
            if change == 'new_member':
                # A concurrent capacity change must win over a pending new admission.
                control.execute('SELECT id FROM organizations WHERE id=%s FOR KEY SHARE', (org,))
            elif change == 'disable_org':
                control.execute("UPDATE organizations SET status='suspended' WHERE id=%s", (org,))
            else:
                control.execute("UPDATE org_members SET status='disabled' WHERE org_id=%s AND user_id=%s",
                                (org, user))
            pending = executor.submit(admit, 'new' if change == 'new_member' else 'known')
            deadline = time.monotonic()+2
            while not control.execute("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                                      WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]:
                assert not pending.done() and time.monotonic() < deadline
                time.sleep(.01)
            if change == 'new_member':
                control.execute('UPDATE organizations SET max_members=1 WHERE id=%s', (org,))
        with pytest.raises(Forbidden):
            pending.result(timeout=5)
        assert control.execute('SELECT count(*) FROM org_members WHERE org_id=%s', (org,)).fetchone() == (1,)
        assert control.execute('SELECT consumed_by FROM desktop_wecom_admissions WHERE org_id=%s',
                               (org,)).fetchone() == (None,)
