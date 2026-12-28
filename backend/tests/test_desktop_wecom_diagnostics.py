"""WeCom callbacks use one opaque receipt, without recording browser or provider secrets."""
import re
from unittest.mock import AsyncMock, Mock

import psycopg
import pytest
from redis.exceptions import RedisError

from services.desktop_sessions import Denied, Forbidden
from services.wecom import access_token_manager
from tests import test_desktop_wecom as qr

desktop = qr.desktop
isolated_redis = qr.isolated_redis
sessions = qr.sessions


@pytest.mark.parametrize(('cause', 'error', 'kind'), [
    ('state', 'wecom_state_invalid', 'rejected'),
    ('attempt', 'wecom_attempt_invalid', 'rejected'),
    ('configuration', 'wecom_configuration_unavailable', 'rejected'),
    ('provider_token', 'wecom_exchange_failed', 'provider'),
    ('provider_identity', 'wecom_identity_unavailable', 'rejected'),
    ('mapping', 'wecom_admission_denied', 'rejected'),
    ('admission_mapped', 'wecom_service_unavailable', 'database'),
    ('admission_unmapped', 'wecom_admission_denied', 'rejected'),
    ('admission_ambiguous', 'wecom_admission_denied', 'rejected'),
    ('verification', 'wecom_service_unavailable', 'redis'),
    ('grant', 'wecom_grant_failed', 'rejected'),
])
def test_callback_receipt(desktop, monkeypatch, cause, error, kind):
    client, oauth = desktop
    provider = client.app.state.desktop_wecom
    logger = Mock()
    monkeypatch.setattr('services.desktop_wecom.logger', logger)
    owner, query = qr.begin(client, browser=cause == 'grant')
    query['code'] = 'private-fake-code'
    rows = oauth.db.rows['wecom_user_mappings']
    if cause == 'state':
        query['state'] = 'xl.invalid'
    elif cause == 'attempt':
        assert client.post(qr.PREFIX+'cancel', json=owner).status_code == 200
    elif cause == 'configuration':
        oauth.db.rows['organizations'][0]['wecom_corp_id'] = 'different'
    elif cause.startswith('provider'):
        del oauth.exchange_code
        token = None if cause == 'provider_token' else 'private-provider-token'
        monkeypatch.setattr('services.wecom_oauth_service.get_access_token', AsyncMock(return_value=token))
        agent = AsyncMock()
        agent.__aenter__.return_value.get.return_value = Mock(
            json=Mock(return_value={'errcode': 0, 'openid': 'private-openid'}))
        monkeypatch.setattr('services.wecom_oauth_service.httpx.AsyncClient', Mock(return_value=agent))
    elif cause == 'mapping':
        rows.clear()
    elif cause.startswith('admission'):
        if cause == 'admission_unmapped':
            rows.clear()
        elif cause == 'admission_ambiguous':
            rows.append(rows[0])
        failure = psycopg.errors.InsufficientPrivilege('private-db') if cause == 'admission_mapped' else Forbidden()
        provider.admission = Mock(provision_if_eligible=Mock(side_effect=failure))
    elif cause == 'verification':
        monkeypatch.setattr(provider.sessions, 'verified', Mock(side_effect=RedisError('private-error')))
    elif cause == 'grant':
        monkeypatch.setattr(provider.sessions, 'browser_grant', Mock(side_effect=Denied()))

    response = client.get(qr.CALLBACK, params=query)
    rid = response.headers['x-request-id']
    assert response.status_code == 400 and re.fullmatch('[a-f0-9]{32}', rid)
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['referrer-policy'] == 'no-referrer'
    assert response.headers['x-error-code'] == error
    assert rid in response.text and error in response.text
    logger.warning.assert_called_once()
    template, *args = logger.warning.call_args.args
    event = template.format(*args)
    assert f'request_id={rid} stage={cause} kind={kind} error={error}' in event
    if cause == 'admission_mapped':
        assert 'sqlstate=42501' in event
    for private in ('private-', 'staff', *owner.values(), *query.values()):
        assert private not in event and private not in response.text


def test_receipt_replay_is_distinct_and_single_use(desktop):
    client, oauth = desktop
    _, query = qr.begin(client)
    first = client.get(qr.CALLBACK, params=query)
    replay = client.get(qr.CALLBACK, params=query)
    assert first.status_code == 200 and 'x-error-code' not in first.headers
    assert first.headers['x-request-id'] != replay.headers['x-request-id']
    assert replay.headers['x-error-code'] == 'wecom_state_invalid'
    oauth.exchange_code.assert_awaited_once()


def test_fingerprint_is_not_a_log_field():
    scope = 'example:desktop:private-fingerprint'
    assert access_token_manager._log_scope(scope) == 'desktop'
    assert access_token_manager._redis_key(scope) != access_token_manager._redis_key('example')


def test_admission_lock_timeout_is_identifiable(desktop, monkeypatch):
    client, _ = desktop
    _, query = qr.begin(client)
    logger = Mock()
    monkeypatch.setattr('services.desktop_wecom.logger', logger)
    client.app.state.desktop_wecom.admission = Mock(
        provision_if_eligible=Mock(side_effect=psycopg.errors.LockNotAvailable('private-sql')))
    response = client.get(qr.CALLBACK, params=query)
    assert response.status_code == 400
    assert response.headers['x-error-code'] == 'wecom_admission_busy'
    template, *args = logger.warning.call_args.args
    assert 'sqlstate=55P03' in template.format(*args)
    assert 'private-sql' not in response.text + template.format(*args)
