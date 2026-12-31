"""Keep the requested object through canonical URL changes and thread responses."""
from unittest.mock import AsyncMock

import pytest

from services.agent.agent_reach import public_adapters, social_adapters
from services.agent.agent_reach.contracts import ReachError, ReachRequest


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['read', 'transcript'])
@pytest.mark.parametrize('data', [{'id': 'zzzzzzzzzzz'}, {'webpage_url': 'https://youtu.be/zzzzzzzzzzz'}])
async def test_wrong_youtube_target_before_caption_fetch(tmp_path, action, data):
    (tmp_path / 'node').touch()
    runner = AsyncMock(bin_dir=tmp_path)
    runner.run.return_value = data
    http = AsyncMock()
    request = ReachRequest(task='读取', action=action, platform='youtube', url='https://youtu.be/abcdefghijk')
    with pytest.raises(ReachError) as error:
        await public_adapters.youtube(request, runner, http)
    assert error.value.code == 'UPSTREAM_CHANGED'
    http.get.assert_not_awaited()


async def read(site, url, data):
    request = ReachRequest(task='读取', action='read', platform=site, url=url)
    runner = AsyncMock()
    runner.run.return_value = {'ok': True, 'data': data}
    connection = {'secret': {'auth_token': 'test', 'ct0': 'test', 'cookies': {'session': 'test'}}}
    return await social_adapters.query_social(request, runner, None if site == 'bilibili' else connection)


@pytest.mark.asyncio
@pytest.mark.parametrize('site,url,data', [
    ('twitter', 'https://x.com/i/status/123', [{'id': '456'}]),
    ('reddit', 'https://reddit.com/r/test/comments/abc/', {'post': {'permalink': '/comments/xyz/'}}),
    ('bilibili', 'https://www.bilibili.com/video/BV1234567890', {'video': {'bvid': 'BV0123456789'}}),
])
async def test_conflicting_social_target(site, url, data):
    with pytest.raises(ReachError) as error:
        await read(site, url, data)
    assert error.value.code == 'UPSTREAM_CHANGED'


@pytest.mark.asyncio
async def test_thread_and_reddit_outbound_link():
    result = await read('twitter', 'https://twitter.com/demo/status/123', [{'id': 456}, {'id': 123}])
    assert [row.url for row in result.items] == ['https://x.com/i/status/123']
    result = await read('reddit', 'https://reddit.com/r/test/comments/abc/',
                        {'post': {'id': 'abc', 'permalink': '/r/test/comments/abc/title/', 'url': 'https://example.org'}})
    assert result.items[0].url == 'https://www.reddit.com/r/test/comments/abc/title/'
