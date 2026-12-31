"""A missing result collection cannot establish that a search matched nothing."""
import json
from unittest.mock import AsyncMock

import pytest

from services.agent.agent_reach import public_adapters
from services.agent.agent_reach.contracts import ReachError, ReachRequest


async def search(site, payload, tmp_path):
    request = ReachRequest(task='搜索', platform=site, action='search', query='测试')
    if site == 'github':
        http = AsyncMock()
        http.get.return_value = json.dumps(payload)
        return await public_adapters.github(request, http)
    runner = AsyncMock(bin_dir=tmp_path)
    runner.run.return_value = payload
    return await public_adapters.youtube(request, runner, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('site,key', [('github', 'items'), ('youtube', 'entries')])
@pytest.mark.parametrize('rows', [None, {}, '', [None], [{}], [{'id': {}}]])
async def test_invalid_collection_or_row(site, key, rows, tmp_path):
    with pytest.raises(ReachError) as error:
        await search(site, {} if rows is None else {key: rows}, tmp_path)
    assert error.value.code == 'UPSTREAM_CHANGED'


@pytest.mark.asyncio
@pytest.mark.parametrize('site,key', [('github', 'items'), ('youtube', 'entries')])
async def test_empty_search(site, key, tmp_path):
    result = await search(site, {key: []}, tmp_path)
    assert result.to_agent_result().status == 'empty'


@pytest.mark.asyncio
async def test_public_search_order_and_visibility(tmp_path):
    data = {'items': [{'private': True}, {'full_name': 'org/demo', 'html_url': 'https://github.com/org/demo'}]}
    result = await search('github', data, tmp_path)
    assert [item.title for item in result.items] == ['org/demo']
    data = {'entries': [{'id': 'abcdefghijk'}, {'id': 'zyxwvutsrqp'}]}
    result = await search('youtube', data, tmp_path)
    assert [item.url.split('=')[-1] for item in result.items] == ['abcdefghijk', 'zyxwvutsrqp']


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [None, '', ' ', {}])
async def test_note_without_token_is_summary_only(missing):
    from services.agent.agent_reach.xhs_adapter import XHSAdapter
    adapter = XHSAdapter.__new__(XHSAdapter)
    adapter.identity = AsyncMock()
    adapter.call = AsyncMock(return_value={'feeds': [
        {'id': 'abc', 'xsecToken': missing, 'noteCard': {'displayTitle': '摘要'}},
        {'id': 'def', 'xsecToken': 'valid+token'},
    ]})
    result = await adapter.read(ReachRequest(task='搜索', platform='xiaohongshu', action='search', query='词'))
    summary, detail = result.items
    assert summary.url == 'https://www.xiaohongshu.com/explore/abc'
    assert '摘要' in summary.content and '缺少' in summary.content
    with pytest.raises(ReachError) as error:
        adapter.target(summary.url)
    assert error.value.code == 'INVALID_URL'
    assert adapter.target(detail.url) == {'feed_id': 'def', 'xsec_token': 'valid+token'}
    assert result.to_agent_result().status == 'partial'
    adapter.call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [
    [], None, {'feeds': {}}, {'feeds': [{'id': 'abc', 'noteCard': [1]}]},
    {'feeds': [{'id': 'abc', 'noteCard': {'displayTitle': []}}]},
    {'feeds': [{'id': 'abc', 'noteCard': {'displayTitle': 1}}]},
])
async def test_malformed_note_search(payload):
    from services.agent.agent_reach.xhs_adapter import XHSAdapter
    adapter = XHSAdapter.__new__(XHSAdapter)
    adapter.identity = AsyncMock()
    adapter.call = AsyncMock(return_value=payload)
    with pytest.raises(ReachError) as error:
        await adapter.read(ReachRequest(task='搜索', platform='xiaohongshu', action='search', query='词'))
    assert error.value.code == 'UPSTREAM_CHANGED'


@pytest.mark.asyncio
async def test_note_search_optional_titles():
    from services.agent.agent_reach.xhs_adapter import XHSAdapter
    adapter = XHSAdapter.__new__(XHSAdapter)
    adapter.identity = AsyncMock()
    adapter.call = AsyncMock(return_value={'feeds': [
        {'id': 'a'}, {'id': 'b', 'noteCard': None}, {'id': 'c', 'noteCard': {'displayTitle': None}},
    ]})
    result = await adapter.read(ReachRequest(task='搜索', platform='xiaohongshu', action='search', query='词'))
    assert [item.title for item in result.items] == ['小红书帖子'] * 3
