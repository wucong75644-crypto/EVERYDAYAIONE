"""Synthetic comment reads through account admission and the adapter boundary."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler, service, social_adapters
from services.agent.agent_reach.contracts import ReachError, ReachItem, ReachRequest, ReachResult


@pytest.fixture
def comments(monkeypatch):
    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_platforms='bilibili',
                               agent_reach_timeout_seconds=10, agent_reach_bin_dir='',
                               social_ops_enabled=True)
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    executor = SimpleNamespace(execution_budget=None, db=SimpleNamespace(pool=None),
                               user_id=str(uuid4()), org_id=str(uuid4()))
    args = dict(task='读评论', platform='bilibili', action='read_comments',
                url='https://www.bilibili.com/video/BV1234567890', connection_id=str(uuid4()))
    monkeypatch.setattr(handler.Connections, 'load', Mock(return_value={'account_id': 'demo'}))
    budget = Mock()
    monkeypatch.setattr('services.agent.agent_reach.access_budget.AccessBudgetService', lambda *_: budget)
    upstream = AsyncMock(return_value=ReachResult('bilibili', 'test', [
        ReachItem(str(i), args['url'] + f'#reply{i}', '同' * 3000, 'comment') for i in range(2)
    ]))
    monkeypatch.setattr(social_adapters, 'query_social', upstream)
    return executor, args, settings, budget, upstream


@pytest.mark.asyncio
@pytest.mark.parametrize('cursor', [
    'bad', 'catalog:next', 'v1:short:0:0', 'v2:' + 'a'*64 + ':0:0',
    'v1:' + 'g'*64 + ':0:0', 'v1:' + 'a'*64 + ':-1:0', 'v1:' + 'a'*64 + ':0:+3',
])
async def test_bad_comment_cursor_never_reserves_or_queries(comments, cursor):
    executor, args, settings, budget, upstream = comments
    args['cursor'] = cursor
    result = await handler.execute_reach(executor, args)
    assert result.error_message == 'INVALID_CURSOR'
    with pytest.raises(ReachError) as caught:
        await service.execute(ReachRequest(**args), settings, timeout=5)
    assert caught.value.code == 'INVALID_CURSOR'
    budget.reserve.assert_not_called()
    budget.settle.assert_not_called()
    upstream.assert_not_awaited()


@pytest.mark.asyncio
async def test_comment_cursor_checks_result_and_target_after_dispatch(comments):
    executor, args, _, budget, upstream = comments
    first = await handler.execute_reach(executor, args)
    cursor = first.metadata['pagination']['next_cursor']
    last = await handler.execute_reach(executor, dict(args, cursor=cursor))
    assert not last.metadata['pagination']['has_more_text']
    sources = first.metadata['sources'] + last.metadata['sources']
    assert ''.join(s['content'] for s in sources) == '同' * 6000
    assert len({s['url'] for s in sources}) == 2
    assert upstream.await_count == 2
    for change in (dict(url=args['url'] + '1'), dict(connection_id=str(uuid4())), dict(page=2)):
        result = await handler.execute_reach(executor, dict(args, cursor=cursor, **change))
        assert result.error_message == 'CONTENT_CHANGED'
    for position in ('2:0', '1:3001'):
        bad = cursor.rsplit(':', 2)[0] + ':' + position
        result = await handler.execute_reach(executor, dict(args, cursor=bad))
        assert result.error_message == 'INVALID_CURSOR'
    upstream.return_value.items.pop()
    changed = await handler.execute_reach(executor, dict(args, cursor=cursor))
    assert changed.error_message == 'CONTENT_CHANGED'
    assert budget.reserve.call_count == budget.settle.call_count == upstream.await_count == 8


@pytest.mark.parametrize('page,more,next_page,status', [
    (2, True, 3, 'partial'), (2, False, 3, 'partial'),
    (100, True, None, 'partial'), (3, False, None, 'empty'),
])
@pytest.mark.parametrize('platform', ['bilibili', 'xiaohongshu'])
def test_empty_comment_scope(platform, page, more, next_page, status):
    from services.agent.agent_reach.pagination import paginate

    req = SimpleNamespace(platform=platform, action='read_comments', page=page, cursor='',
                          url='https://example.org', max_results=10, connection_id=None)
    raw = ReachResult(platform, 'fixture', pagination=dict(page=page, platform_has_more=more,
                                                          next_page=next_page))
    result = paginate(raw, req).to_agent_result()
    assert result.status == status and '本页' in result.summary and '查询已完成' not in result.summary
    assert result.metadata['pagination']['next_page'] == next_page
    assert not result.metadata['pagination']['next_cursor']
    assert ('100页限制' in result.summary) == (page == 100)


def test_public_bili_comment_limit_in_offer_and_guide():
    from tests.test_catalog_usage_24 import build_legacy_catalog, context, lookup, offered

    catalog = build_legacy_catalog()
    ctx = context(feature_flags={'agent_reach_enabled': True})
    tool = offered(catalog, 'agent_reach', ctx)
    guide = lookup(catalog, 'agent_reach', 'read_comments', ctx=ctx)
    for definition in (tool, guide):
        field = definition['parameters']['properties']['max_results']
        assert (field['minimum'], field['maximum']) == (1, 10)
        assert all(term in field['description'] for term in (
            'B站', '无账号', '首页', '返回顺序', '最多展示', '顶层评论', '默认5', '上游'))
    search = lookup(catalog, 'agent_reach', 'search', ctx=ctx)
    assert '评论' not in search['parameters']['properties']['max_results']['description']
