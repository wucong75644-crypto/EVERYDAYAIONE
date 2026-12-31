"""No live accounts. Exercise submission and original receipt replay."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler, write_adapters
from services.agent.agent_reach.contracts import ReachError, ReachRequest, ReachResult


@pytest.mark.asyncio
@pytest.mark.parametrize('data', [
    {'id': ' '}, {'id': {'id': 'bad'}}, {'id': 'thread', 'snippet': {'videoId': 'other'}},
    {'id': 'thread', 'snippet': {'topLevelComment': {'snippet': {'authorChannelId': {'value': 'other'}}}}},
])
async def test_youtube_rejects_unusable_or_conflicting_evidence(data):
    args = ReachRequest(task='评论', action='create_comment', content='正文', platform='youtube',
                        url='https://youtu.be/abcdefghijk', connection_id=str(uuid4()))
    http = AsyncMock()
    http.get.return_value = b'{"items":[{"id":"demo"}]}'
    http.request.return_value = json.dumps(data)
    with pytest.raises(ReachError) as error:
        await write_adapters.write(args, dict(account_id='demo', secret={'access_token':'test'}), None, http, None)
    assert error.value.code == 'WRITE_UNCERTAIN'
    http.request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('site,url,evidence', [
    ('youtube', 'https://youtu.be/abcdefghijk', {'remote_id': 'thread'}),
    ('twitter', 'https://x.com/i/status/123', {'remote_id': '123'}),
    ('bilibili', 'https://www.bilibili.com/video/BV1234567890', {'remote_id': '456'}),
    ('reddit', 'https://www.reddit.com/r/test/comments/abc/', {'remote_id': 'xyz'}),
    ('xiaohongshu', 'https://www.xiaohongshu.com/explore/demo', {'confirmed': True}),
])
@pytest.mark.parametrize('damage', [{}, {'target':'other'}, {'action':'set_like'}, {'account_id':'other'},
                                     {'remote_id':{}}, {'remote_id':' '}, {'remote_id':True}, {'confirmed':False, 'remote_id':'123'}])
async def test_comment_evidence_first_and_replay(monkeypatch, site, url, evidence, damage):
    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_platforms=site,
                               agent_reach_timeout_seconds=10, agent_reach_bin_dir='',
                               agent_reach_media_staging_dir='', agent_reach_write_actions=site+':create_comment')
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.agent.agent_reach.login_providers.youtube_credentials',
                        AsyncMock(return_value={'account_id': 'demo', 'credential_version': 1}))
    executor = SimpleNamespace(execution_budget=None, db=SimpleNamespace(pool=None),
                               user_id=str(uuid4()), org_id=str(uuid4()))
    args = dict(task='评论', platform=site, action='create_comment', content='正文',
                url=url, connection_id=str(uuid4()))
    store = Mock()
    store.load.return_value = {'account_id': 'demo', 'credential_version': 1}
    receipt = dict(action='create_comment', target=url, account_id='demo', **evidence) | damage
    store.reserve.side_effect = [('op', None), ('op', dict(state='succeeded', receipt=receipt))]
    monkeypatch.setattr(handler, 'Connections', lambda *_: store)
    monkeypatch.setattr(handler, 'current_dispatch_call_id', lambda: 'call')
    send = AsyncMock(return_value=ReachResult(site, 'test', receipt=receipt))
    monkeypatch.setattr(handler, 'write', send)
    for expected_code in ('TOOL_OUTCOME_UNKNOWN', 'TOOL_PREVIOUS_UNCERTAIN'):
        result = await handler.execute_reach(executor, args)
        if damage:
            assert result.metadata['public_error_code'] == expected_code
            assert result.status == 'error' and result.metadata['submission_state'] == 'uncertain'
        else:
            assert result.status == 'success' and result.metadata['receipt'] == receipt
    send.assert_awaited_once()
    store.settle.assert_called_once_with('op', 'uncertain' if damage else 'succeeded', {} if damage else receipt)
    if not damage:
        store.reserve.side_effect = None
        store.reserve.return_value = ('different-op', None)
        send.return_value = ReachResult(site, 'test', status='error', receipt=receipt)
        failure = await handler.execute_reach(executor, args)
        assert failure.status == 'error' and failure.metadata['submission_state'] == 'uncertain'
        store.settle.assert_called_with('different-op', 'uncertain', {})


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [{}, {'target': 'other'}, {'action': 'set_like'},
                                   {'account_id': 'other'}, {'id': ['456']}])
async def test_twitter_raw_reply_before_projection(extra):
    request = ReachRequest(task='评论', action='create_comment', content='正文', platform='twitter',
                           url='https://x.com/i/status/123', connection_id=str(uuid4()))
    runner = AsyncMock()
    runner.run.side_effect = [{'ok': True, 'data': {'user': {'id': 'demo'}}},
                              {'success': True, 'id': '456'} | extra]
    connection = dict(account_id='demo', secret={'auth_token': 'test', 'ct0': 'test'})
    if extra:
        with pytest.raises(ReachError) as error:
            await write_adapters.write(request, connection, runner, None, None)
        assert error.value.code == 'WRITE_UNCERTAIN'
    else:
        result = await write_adapters.write(request, connection, runner, None, None)
        assert result.receipt['remote_id'] == '456'
    assert runner.run.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('bvid', ['BV1234567890', 'BV0123456789'])
async def test_bili_comment_checks_video_before_send(monkeypatch, bvid):
    import sys
    from services.agent.agent_reach import bili_bridge

    send = AsyncMock(return_value={'rpid': 123})
    comment = SimpleNamespace(send_comment=send, CommentResourceType=SimpleNamespace(VIDEO=1))
    video = SimpleNamespace(Video=Mock(return_value=SimpleNamespace(
        get_info=AsyncMock(return_value={'aid': 1, 'bvid': bvid}))))
    monkeypatch.setitem(sys.modules, 'bilibili_api', SimpleNamespace(Credential=Mock(), comment=comment, video=video))
    monkeypatch.setitem(sys.modules, 'bilibili_api.utils.network', SimpleNamespace(request_settings=Mock()))
    monkeypatch.setitem(sys.modules, 'bili_cli.client', SimpleNamespace(get_self_info=AsyncMock(return_value={'mid': 1})))
    payload = dict(secret={}, account_id='1', bvid='BV1234567890',
                   request=dict(action='create_comment', content='正文', url='https://www.bilibili.com/video/BV1234567890'))
    if bvid != payload['bvid']:
        with pytest.raises(ValueError):
            await bili_bridge.execute(payload)
        send.assert_not_awaited()
    else:
        result = await bili_bridge.execute(payload)
        assert result['receipt']['remote_id'] == '123'
        send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('rows,confirmed', [
    ([dict(id='other')], True), ([], False), ([{}], False),
    ([dict(id='other'), dict(id=' ')], False),
    ([dict(id='demo'), {}], False), ([None, dict(id='demo')], False),
])
async def test_youtube_comment_preflight_evidence(rows, confirmed):
    from services.agent.agent_reach.contracts import YouTubeChannelMismatch

    request = ReachRequest(task='评论', action='create_comment', content='正文', platform='youtube',
                           url='https://youtu.be/abcdefghijk', connection_id=str(uuid4()))
    http = AsyncMock()
    http.get.return_value = json.dumps(dict(items=rows))
    with pytest.raises(ReachError) as error:
        await write_adapters.write(request, dict(account_id='demo', secret={'access_token':'test'}), None, http, None)
    assert isinstance(error.value, YouTubeChannelMismatch) is confirmed
    assert error.value.code == ('ACCOUNT_MISMATCH' if confirmed else 'UPSTREAM_CHANGED')
    http.get.assert_awaited_once()
    http.request.assert_not_awaited()
