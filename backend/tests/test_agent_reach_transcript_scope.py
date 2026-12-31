"""Distinguish actual caption text from empty events and unsupported parts."""
import json
from unittest.mock import AsyncMock

import pytest

from services.agent.agent_reach import public_adapters, service, social_adapters
from services.agent.agent_reach.contracts import ReachError, ReachRequest

BILI = 'https://www.bilibili.com/video/BV1234567890'


@pytest.mark.parametrize('action', ['auto', 'transcript'])
@pytest.mark.parametrize('query', ['p=2', 'p=1&p=2', 'p=2&p=1', 'p=', 'p=bad'])
def test_bili_part_before_channel(action, query):
    with pytest.raises(ReachError) as error:
        service.resolve(ReachRequest(task='字幕', action=action, url=BILI + '?' + query))
    assert error.value.code == 'UNSUPPORTED_OPERATION'
    assert service.resolve(ReachRequest(task='字幕', action=action, url=BILI + '?p=1')).action == 'transcript'
    assert service.resolve(ReachRequest(task='简介', action='read', url=BILI + '?p=2')).action == 'read'


@pytest.mark.asyncio
@pytest.mark.parametrize('site', ['youtube', 'bilibili'])
@pytest.mark.parametrize('text,error', [('  \n', 'NO_TRANSCRIPT'), ([], 'UPSTREAM_CHANGED'), ('正文', None)])
async def test_caption_text(tmp_path, site, text, error):
    runner = AsyncMock(bin_dir=tmp_path)
    if site == 'youtube':
        (tmp_path / 'node').touch()
        request = ReachRequest(task='字幕', action='transcript', platform=site, url='https://youtu.be/abcdefghijk')
        runner.run.return_value = {'subtitles': {'en': [{'ext': 'json3', 'url': 'https://example.org/demo'}]}}
        http = AsyncMock()
        http.get.return_value = json.dumps({'events': [{'segs': [{'utf8': text}]}]})
        operation = public_adapters.youtube(request, runner, http)
    else:
        request = ReachRequest(task='字幕', action='transcript', platform=site, url=BILI)
        runner.run.return_value = {'ok': True, 'data': {'subtitle': {'available': True, 'text': text}}}
        operation = social_adapters.query_social(request, runner, None)
    if error:
        with pytest.raises(ReachError) as caught:
            await operation
        assert caught.value.code == error
    else:
        result = await operation
        assert result.items[0].kind == 'transcript' and text in result.items[0].content


def test_transcript_guide_limits_bili_to_first_part():
    from tests.test_catalog_usage_24 import build_legacy_catalog, context, lookup, offered

    catalog = build_legacy_catalog()
    ctx = context(feature_flags={'agent_reach_enabled': True})
    tool = offered(catalog, 'agent_reach', ctx)
    guide = lookup(catalog, 'agent_reach', 'transcript', ctx=ctx)
    for description in (tool['description'], guide['description']):
        assert 'B站仅支持第1分P字幕' in description
        assert '简介' in description and '不能' in description
