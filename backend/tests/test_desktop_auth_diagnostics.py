"""Desktop login diagnostics stay server-side and exclude all submitted values."""
from unittest.mock import Mock

import pytest
from redis.exceptions import ResponseError

from services import desktop_sessions
from tests import test_desktop_phone as phone
from tests.test_desktop_phone import CODE, PASSWORD, PHONE, START

desktop = phone.desktop
password_hash = phone.password_hash
isolated_redis = phone.isolated_redis
store = phone.store
service = phone.service


@pytest.fixture
def events(monkeypatch):
    sink = Mock()
    monkeypatch.setattr('api.routes.desktop_auth.logger', sink)
    monkeypatch.setattr('services.sms_service.logger', sink)
    return sink.warning


def assert_private(events, response, attempt, stage):
    rows = [args[0].format(*args[1:]) for args, _ in events.call_args_list]
    assert rows and all(response['request_id'] in row for row in rows)
    assert f'stage={stage}' in rows[-1]
    assert stage not in str(response)
    for value in (PHONE, PASSWORD, CODE, *attempt.values(), 'private-error'):
        assert all(value not in row for row in rows)
    return rows


@pytest.mark.parametrize('reason', ['missing_or_expired', 'mismatch', 'inactive'])
def test_sms_rejection_diagnostic(desktop, events, reason, store, service):
    owner = desktop.auth('start', dict(START, method='sms'))
    owner.pop('expires_in')
    payload = dict(owner, phone=PHONE)
    if reason == 'mismatch':
        desktop.auth('send-code', payload)
    elif reason == 'inactive':
        store.set(service._get_redis_key(PHONE, 'login'), 'pending:private-error')
    response = desktop.auth('login/phone', dict(payload, code='987654'), 400)
    assert response['error']['code'] == 'invalid_grant'
    rows = assert_private(events, response, owner, 'sms_verify')
    assert f'reason={reason}' in rows[0]
    if reason == 'mismatch':
        assert desktop.auth('login/phone', dict(payload, code=CODE))['status'] == 'ready'


@pytest.mark.parametrize('stage', ['attempt', 'membership', 'password_check', 'grant'])
def test_password_failure_diagnostic(desktop, events, monkeypatch, stage):
    owner = desktop.auth('start', dict(START, method='password'))
    owner.pop('expires_in')
    payload = dict(owner, phone=PHONE, password=PASSWORD)
    if stage == 'attempt':
        payload['attempt_secret'] += 'private-error'
    elif stage == 'membership':
        desktop.db.rows['org_members'].clear()
    elif stage == 'password_check':
        payload['password'] += 'x'
    else:
        failure = ResponseError('private-error ' + PASSWORD + PHONE + owner['attempt_secret'])
        monkeypatch.setattr(desktop_sessions.DesktopSessions, '_grant', Mock(side_effect=failure))
    response = desktop.auth('login/password', payload, 503 if stage == 'grant' else 400)
    rows = assert_private(events, response, owner, stage)
    if stage == 'grant':
        assert 'kind=redis' in rows[-1]
