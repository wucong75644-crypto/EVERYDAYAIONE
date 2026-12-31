"""List only the requested site's public summaries, without resolving an account."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler
from services.tools import build_legacy_catalog
from tests.test_catalog_usage_24 import context, lookup


@pytest.mark.asyncio
@pytest.mark.parametrize('platform,expected', [(None, [0, 1, 2]), ('auto', [0, 1, 2]),
                                                ('twitter', [0, 2]), ('reddit', [1]), ('youtube', [])])
async def test_list_connections_scoped_projection(monkeypatch, platform, expected):
    executor = SimpleNamespace(user_id=str(uuid4()), org_id=str(uuid4()),
                               db=SimpleNamespace(pool=None), execution_budget=None)
    rows = [dict(id=str(uuid4()), platform=site, account_id=str(i), display_name='同名')
            for i, site in enumerate(('twitter', 'reddit', 'twitter'))]

    def authorized_rows(store):
        assert store.scope.org_id == executor.org_id
        assert store.scope.actor_user_id == executor.user_id
        return [dict(row, secret_envelope='private', credential_version=7) for row in rows]

    monkeypatch.setattr(handler.Connections, 'list', authorized_rows)
    monkeypatch.setattr(handler, 'resolve', lambda *_: pytest.fail('unexpected routing'))
    monkeypatch.setattr('core.config.get_settings', lambda: SimpleNamespace(
        agent_reach_enabled=True, agent_reach_timeout_seconds=10))
    args = dict(task='列账号', action='list_connections')
    if platform is not None:
        args['platform'] = platform
    result = await handler.execute_reach(executor, args)
    assert result.status == ('success' if expected else 'empty')
    assert json.loads(result.summary.split('：', 1)[1]) == [rows[i] for i in expected]


def test_list_connections_guide():
    ctx = context(feature_flags={'agent_reach_enabled': True})
    page = lookup(build_legacy_catalog(), 'agent_reach', 'list_connections', ctx=ctx)
    assert set(page['parameters']['properties']) == {'task', 'action', 'platform'}
    assert 'auto' in page['description']


@pytest.mark.asyncio
@pytest.mark.parametrize('secret', [None, {}, {'access_token': ' '}, {'access_token': 1},
                                   {'access_token': 'a b'}, {'access_token': 'expired', 'expires_at': 1},
                                   {'access_token': 'expired', 'expires_at': 'nan'}])
async def test_youtube_comment_no_service_fallback(secret):
    from unittest.mock import AsyncMock
    from services.agent.agent_reach.public_adapters import youtube_comments
    from services.agent.agent_reach.contracts import ReachError, ReachRequest

    request = ReachRequest(task='评论', platform='youtube', action='read_comments',
                           url='https://youtu.be/abcdefghijk', connection_id=str(uuid4()))
    http = AsyncMock()
    with pytest.raises(ReachError) as caught:
        await youtube_comments(request, http, 'service-key', None if secret is None else {'secret': secret})
    assert caught.value.code == 'AUTH_EXPIRED'
    http.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_youtube_comment_denied_once():
    from unittest.mock import AsyncMock
    from services.agent.agent_reach.public_adapters import youtube_comments
    from services.agent.agent_reach.contracts import ReachError, ReachRequest

    request = ReachRequest(task='评论', platform='youtube', action='read_comments',
                           url='https://youtu.be/abcdefghijk', connection_id=str(uuid4()))
    http = AsyncMock()
    http.get.side_effect = ReachError('AUTH_EXPIRED', '401')
    with pytest.raises(ReachError):
        await youtube_comments(request, http, 'service-key', {'secret': {'access_token': 'test-token'}})
    http.get.assert_awaited_once()
    assert http.get.await_args.kwargs['headers'] == {'Authorization': 'Bearer test-token'}


@pytest.mark.asyncio
@pytest.mark.parametrize('fresh', [{'access_token': ' '}, {'access_token': 4}, {'expires_at': 'bad'}])
async def test_youtube_comment_bad_refresh_never_retries(monkeypatch, fresh):
    from unittest.mock import AsyncMock, Mock
    from services.agent.agent_reach import login_providers, service

    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_timeout_seconds=10,
                               agent_reach_platforms='youtube', agent_reach_bin_dir='',
                               agent_reach_youtube_api_key='service-test', social_ops_enabled=True)
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    connection = dict(account_id='demo', secret=dict(refresh_token='refresh-test', expires_at=1))
    load = Mock(return_value=connection)
    monkeypatch.setattr(handler.Connections, 'load', load)
    admission = AsyncMock()
    monkeypatch.setattr(handler, 'reserve_read', admission)
    refresh = AsyncMock(return_value=fresh)
    monkeypatch.setattr(login_providers, 'google_token', refresh)
    http = AsyncMock()
    monkeypatch.setattr(service, 'PublicHTTP', lambda **kwargs: http)
    executor = SimpleNamespace(user_id=str(uuid4()), org_id=str(uuid4()),
                               db=SimpleNamespace(pool=None), execution_budget=None)
    args = dict(task='评论', platform='youtube', action='read_comments',
                url='https://youtu.be/abcdefghijk', connection_id=str(uuid4()))
    result = await handler.execute_reach(executor, args)
    assert result.error_message == 'AUTH_EXPIRED'
    assert load.call_count == 2
    refresh.assert_awaited_once()
    admission.assert_not_awaited()
    http.get.assert_not_awaited()
    assert 'service-test' not in result.summary and 'refresh-test' not in result.summary


@pytest.mark.asyncio
@pytest.mark.parametrize('row,expected', [
    ({'present': False}, 'empty'), ({'present': True}, 'AUTH_REQUIRED'),
    (None, 'ACCESS_DENIED'), ({'present': 0}, 'ACCESS_DENIED'), ({}, 'ACCESS_DENIED'),
    ('failure', 'ACCESS_DENIED'),
])
async def test_youtube_service_key_scope(monkeypatch, row, expected):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock, Mock
    from psycopg import OperationalError
    from services.agent.agent_reach import service

    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_timeout_seconds=10,
                               agent_reach_platforms='youtube', agent_reach_bin_dir='',
                               agent_reach_youtube_api_key='service-test', social_ops_enabled=True)
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    cursor = Mock()
    if row == 'failure':
        cursor.execute.side_effect = OperationalError('private')
    cursor.fetchone.return_value = row
    monkeypatch.setattr(handler.Connections, 'cursor', lambda self: nullcontext(cursor))
    for name in ('list', 'load'):
        monkeypatch.setattr(handler.Connections, name, Mock(side_effect=AssertionError(name)))
    http = AsyncMock()
    http.get.return_value = b'{"items":[]}'
    monkeypatch.setattr(service, 'PublicHTTP', lambda **kwargs: http)
    executor = SimpleNamespace(user_id=str(uuid4()), org_id=str(uuid4()),
                               db=SimpleNamespace(pool=None), execution_budget=None)
    result = await handler.execute_reach(executor, dict(task='评论', platform='youtube', action='read_comments',
                                                      url='https://youtu.be/abcdefghijk'))
    sql, params = cursor.execute.call_args.args
    assert 'SELECT EXISTS' in sql and "platform='youtube'" in sql and "status='active'" in sql
    assert 'org_id=%s' in sql and params == (executor.org_id,)
    assert 'service-test' not in result.summary and 'private' not in result.summary
    if expected == 'empty':
        assert result.status == 'empty'
        http.get.assert_awaited_once()
        assert http.get.await_args.kwargs['headers'] == {'X-Goog-Api-Key': 'service-test'}
    else:
        assert result.error_message == expected
        http.get.assert_not_awaited()
