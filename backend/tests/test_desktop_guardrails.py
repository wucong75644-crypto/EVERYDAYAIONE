"""Runtime grants, stale Redis attempts and live HTTP limits on socket-only stores."""
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from api.routes.desktop_auth import RedisDesktopLimit, phone_router
from core.local_db import LocalDBClient
from main import create_app
from services.desktop_sessions import PersistentDesktopSessions
from tests import test_desktop_admission, test_sms_delivery
from tests.test_desktop_full_flow import ACTIONS, PREFIX
from tests.test_desktop_sessions import START

cluster = test_desktop_admission.cluster
isolated_redis = test_sms_delivery.isolated_redis


def test_runtime_cannot_change_table_definitions_or_truncate(cluster):
    with psycopg.connect(**cluster) as c, c.transaction(force_rollback=True):
        c.execute("SET LOCAL ROLE everydayai")
        c.execute("CREATE TABLE credit_transactions(id uuid PRIMARY KEY)")
        c.execute((test_desktop_admission.SQL / '398_desktop_inference.sql').read_text())
        c.execute("SET LOCAL ROLE everydayai")
        assert c.execute("SELECT current_user").fetchone() == ('everydayai',)
        for table in ('desktop_attempts', 'desktop_sessions', 'desktop_spent_refresh',
                      'desktop_wecom_admissions', 'desktop_inference'):
            assert c.execute("SELECT tableowner FROM pg_tables WHERE schemaname='public' AND tablename=%s",
                             (table,)).fetchone() == ('everydayai_owner',)
            for stmt in ('ALTER TABLE {} DISABLE ROW LEVEL SECURITY', 'TRUNCATE TABLE {} CASCADE'):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                    c.execute(sql.SQL(stmt).format(sql.Identifier('public', table)))


def test_restoring_redis_cannot_resume_cancelled_sms(cluster, isolated_redis):
    org = str(uuid4())
    isolated_redis.flushdb()
    with psycopg.connect(**cluster) as c:
        c.execute("ALTER ROLE everydayai LOGIN")
    db = LocalDBClient(make_conninfo(**(cluster | dict(user='everydayai'))))
    try:
        sessions = PersistentDesktopSessions(isolated_redis, lambda *_: True, db=db, enabled_orgs=[org],
                                             access_seconds=60, family_seconds=600)
        sms = AsyncMock()
        app = FastAPI()
        app.include_router(phone_router(sessions=sessions, identity=Mock(), sms=sms,
                                        enforce_limit=RedisDesktopLimit(isolated_redis, dict.fromkeys(ACTIONS, 8))))
        with TestClient(app) as client:
            attempt = client.post(PREFIX+'start', json=dict(START, method='sms', org_id=org)).json()
            owner = {k: attempt[k] for k in ('attempt_id', 'attempt_secret')}
            key = 'xl:desktop:attempt:'+owner['attempt_id']
            snapshot = isolated_redis.get(key)
            assert snapshot and client.post(PREFIX+'cancel', json=owner).status_code == 200
            assert not isolated_redis.exists(key)
            isolated_redis.set(key, snapshot, ex=120)
            phone = dict(owner, phone=test_sms_delivery.PHONE)
            assert client.post(PREFIX+'send-code', json=phone).status_code == 400
            assert client.post(PREFIX+'login/phone', json=dict(phone, code='123456')).status_code == 400
            assert client.post(PREFIX+'result', json=owner).json() == {'status': 'cancelled'}
            sms.send_verification_code.assert_not_called()
            sms.verify_code.assert_not_called()
    finally:
        db.close()


def test_all_read_and_logout_limits(isolated_redis):
    """Verify 429 is HTTP-visible even through application-level exception handlers."""
    from api.deps import OrgContext, get_org_context
    from api.routes.desktop import DesktopServices
    from fastapi.responses import HTMLResponse

    isolated_redis.flushdb()
    fields = {key: Mock() for key in DesktopServices.__annotations__}
    fields['enforce_limit'] = RedisDesktopLimit(isolated_redis, dict.fromkeys(ACTIONS, 1))
    deps = DesktopServices(**fields)
    deps.wecom.page.return_value = HTMLResponse('QR')
    deps.identity.bootstrap.return_value = {}
    deps.catalog.return_value = dict(default_model=None, capabilities={})
    deps.ledger.usage.return_value = []
    app = create_app(desktop=deps)
    org = OrgContext(user_id=str(uuid4()), org_id=str(uuid4()), org_role='member')
    app.dependency_overrides[get_org_context] = lambda: org
    client = TestClient(app, headers={'Authorization': 'Bearer fake', 'X-Org-Id': org.org_id})
    try:
        usage = '/api/org/desktop/usage?since=2026-01-01T00:00:00Z&until=2026-01-02T00:00:00Z'
        assert client.get(usage).status_code == 403
        deps.ledger.usage.assert_not_called()
        app.dependency_overrides[get_org_context] = lambda: OrgContext(
            user_id=org.user_id, org_id=org.org_id, org_role='admin')
        for action in [
            lambda: client.get(PREFIX+'qr', params={'ticket': str(uuid4())}),
            lambda: client.post(PREFIX+'logout', json={'refresh_token': str(uuid4())}),
            lambda: client.get('/api/desktop/bootstrap'),
            lambda: client.get(usage),
        ]:
            assert action().status_code == 200
            limited = action()
            assert limited.status_code == 429
            assert 1 <= int(limited.headers['retry-after']) <= 60
        deps.ledger.usage.assert_called_once()
        deps.sessions.logout.assert_called_once()
        deps.sessions.access.assert_called_once()
        deps.wecom.page.assert_called_once()
    finally:
        client.close()


def test_image_submission_quotas_share_async_window_across_routes(isolated_redis):
    from services.desktop_production import QUOTAS
    from api.routes.desktop_auth import Limited
    from starlette.requests import Request

    isolated_redis.flushdb()
    limiter = RedisDesktopLimit(isolated_redis, QUOTAS)
    routes = ('/api/v1/images/generations', '/api/v1/images/edits')
    caller = {'type': 'http', 'client': ('127.0.0.1', 31234)}
    queued = Request({**caller, 'headers': [(b'prefer', b'Respond-Async')]})
    sync = Request({**caller, 'headers': []})
    for employee in ('a', 'b', 'c'):
        for i in range(50):
            limiter(queued, routes[i % 2], employee)
        with pytest.raises(Limited):
            limiter(queued, routes[0], employee)
    with pytest.raises(Limited):
        limiter(queued, routes[0], 'fourth')
    for route in routes:
        for _ in range(10):
            limiter(sync, route, 'employee')
        with pytest.raises(Limited):
            limiter(sync, route, 'employee')


def test_download_rate_shared_office_and_retry_delay(isolated_redis):
    from api.routes.desktop_auth import Limited
    from services.desktop_production import QUOTAS
    from services.desktop_claims import CLAIM_PATH
    from starlette.requests import Request

    isolated_redis.flushdb()
    limiter = RedisDesktopLimit(isolated_redis, QUOTAS)
    request = Request({'type': 'http', 'client': ('127.0.0.1', 31234), 'headers': []})
    for employee in range(6):
        for _ in range(30):
            limiter(request, CLAIM_PATH, str(employee))
        with pytest.raises(Limited) as caught:
            limiter(request, CLAIM_PATH, str(employee))
        assert 58 <= caught.value.seconds <= 60
    with pytest.raises(Limited):
        limiter(request, CLAIM_PATH, 'seventh')
    for key in isolated_redis.scan_iter('xl:desktop:limit:*:ip:*'):
        isolated_redis.pexpire(key, 1750)
    with pytest.raises(Limited) as caught:
        limiter(request, CLAIM_PATH, 'seventh')
    assert caught.value.seconds == 2


def test_shared_download_leases_and_recovery(isolated_redis):
    from services.desktop_inference import Principal
    from services.desktop_claims import ClaimLease

    isolated_redis.flushdb()
    def lease(user):
        return ClaimLease(isolated_redis, Principal('org', user, str(uuid4())), 10)
    a, b, c, d, e = [lease(name) for name in ('a', 'a', 'b', 'b', 'c')]
    assert a.acquire() == b.acquire() == 0
    assert lease('a').acquire() == 1
    assert c.acquire() == d.acquire() == 0
    assert e.acquire() == 2
    a.release()
    assert e.acquire() == 0
    for key in e.keys:
        isolated_redis.zadd(key, {e.token: 1})
    assert lease('c').acquire() == 0
