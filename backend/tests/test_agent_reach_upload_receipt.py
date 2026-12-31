"""Upload acknowledgements stay partial on first dispatch and receipt replay."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.agent.agent_reach import handler
from services.agent.agent_reach.contracts import ReachResult


@pytest.mark.asyncio
@pytest.mark.parametrize('site,stage,video,notice', [
    ('youtube', 'uploaded', 'abcdefghijk', '已上传'),
    ('bilibili', 'submitted', 'BV1234567890', '投稿'),
    ('xiaohongshu', 'backend_submitted', '', '未返回帖子ID'),
])
@pytest.mark.parametrize('damage', [{}, {'account_id': 'other'}, {'action': 'create_post'},
                                     {'stage': 'published'}, {'remote_id': {}}, {'account_id': None},
                                     {'requested_visibility': 'private'}, {'url': 'https://youtu.be/zzzzzzzzzzz'},
                                     {'url': 'https://www.bilibili.com/video/BVabcdefghij'}, {'url': 'invalid'},
                                     {'url': 'https://www.bilibili.com/video/BV1234567890extra'},
                                     {'visibility': 'private'}])
async def test_upload_first_and_replay(monkeypatch, site, stage, video, notice, damage):
    settings = SimpleNamespace(agent_reach_enabled=True, agent_reach_platforms=site,
                               agent_reach_timeout_seconds=10, agent_reach_bin_dir='',
                               agent_reach_media_staging_dir='', agent_reach_write_actions=site+':upload_video')
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    account = {'account_id': 'demo', 'credential_version': 1}
    monkeypatch.setattr('services.agent.agent_reach.login_providers.youtube_credentials',
                        AsyncMock(return_value=account))
    executor = SimpleNamespace(execution_budget=None, db=SimpleNamespace(pool=None),
                               user_id=str(uuid4()), org_id=str(uuid4()))
    roles = ['video', 'cover'] if site == 'bilibili' else ['video']
    media = [dict(name=role, role=role, resource_ref='fref1_demo') for role in roles]
    args = dict(task='上传', platform=site, action='upload_video', content='正文', title='标题',
                media=media, connection_id=str(uuid4()), visibility='public',
                category_id=1, tags=['合成'], original=True)

    @asynccontextmanager
    async def snapshot(*_):
        yield [{'sha256': role} for role in roles]

    monkeypatch.setattr(handler, 'media_snapshot', snapshot)
    store = Mock()
    store.load.return_value = account
    receipt = dict(action='upload_video', stage=stage, account_id='demo', remote_id=video) | damage
    if site == 'youtube':
        receipt['visibility'] = 'private'
        if damage == {'visibility': 'private'}:
            damage = {}
    store.reserve.side_effect = [('op', None), ('op', dict(state='succeeded', receipt=receipt))]
    monkeypatch.setattr(handler, 'Connections', lambda *_: store)
    monkeypatch.setattr(handler, 'current_dispatch_call_id', lambda: 'call')
    send = AsyncMock(return_value=ReachResult(site, 'test', status='partial', receipt=receipt))
    monkeypatch.setattr(handler, 'write', send)
    for expected_code in ('TOOL_OUTCOME_UNKNOWN', 'TOOL_PREVIOUS_UNCERTAIN'):
        result = await handler.execute_reach(executor, args)
        if damage:
            assert result.metadata['public_error_code'] == expected_code
            assert result.status == 'error' and result.metadata['submission_state'] == 'uncertain'
        else:
            assert result.status == 'partial' and result.metadata['receipt'] == receipt
            assert notice in result.summary and result.metadata['warnings']
    send.assert_awaited_once()
    store.settle.assert_called_once_with('op', 'uncertain' if damage else 'succeeded', {} if damage else receipt)


def test_upload_failure_cannot_become_partial():
    from services.agent.agent_reach.contracts import ReachError
    from services.agent.agent_reach.video_upload import verify_upload_result

    receipt = dict(action='upload_video', stage='uploaded', account_id='demo', remote_id='abcdefghijk',
                   url='https://youtu.be/abcdefghijk', requested_visibility='public', visibility='private')
    request = SimpleNamespace(platform='youtube', visibility='public')
    result = ReachResult('youtube', 'test', status='error', receipt=receipt)
    with pytest.raises(ReachError) as error:
        verify_upload_result(result, request, 'demo')
    assert error.value.code == 'WRITE_UNCERTAIN' and result.status == 'error'
    result.status = 'partial'
    verify_upload_result(result, request, 'demo')
    assert result.receipt['visibility'] == 'private'


@pytest.mark.asyncio
@pytest.mark.parametrize('data', [
    {'snippet': {'channelId': 'other'}},
    {'status': {'uploadStatus': 'failed'}},
    {'status': {'uploadStatus': 'rejected'}},
    {'status': {'uploadStatus': 'deleted'}},
    {'snippet': {'channelId': 'demo'}, 'status': {'uploadStatus': 'uploaded'}},
])
async def test_youtube_upload_raw_evidence(data):
    import json
    from services.agent.agent_reach.contracts import ReachError
    from services.agent.agent_reach.video_upload import youtube_upload
    from tests.test_agent_reach_media import video_request

    http = AsyncMock()
    http.get.return_value = b'{"items":[{"id":"demo"}]}'
    http.request.side_effect = [
        (b'', {'location': 'https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test'}),
        json.dumps({'id': 'abcdefghijk', **data}),
    ]
    operation = youtube_upload(video_request(), {'account_id': 'demo', 'secret': {'access_token': 'test'}},
                               http, [{'role': 'video', 'size': 1, 'mime_type': 'video/mp4'}])
    if data.get('status', {}).get('uploadStatus') == 'uploaded':
        result = await operation
        assert result.status == 'partial' and result.receipt['visibility'] == 'unknown'
    else:
        with pytest.raises(ReachError) as error:
            await operation
        assert error.value.code == 'WRITE_UNCERTAIN'
    assert http.request.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('items', ['[{"id":"demo"},{}]', '[null,{"id":"demo"}]'])
async def test_upload_rejects_incomplete_channel_list(items):
    from services.agent.agent_reach.contracts import ReachError
    from services.agent.agent_reach.video_upload import youtube_upload

    http = AsyncMock()
    http.get.return_value = '{"items":' + items + '}'
    checked = AsyncMock()
    with pytest.raises(ReachError) as error:
        await youtube_upload(SimpleNamespace(), dict(account_id='demo', secret={'access_token': 'test'}),
                             http, [{'role': 'video'}], after_identity=checked)
    assert error.value.code == 'UPSTREAM_CHANGED'
    http.get.assert_awaited_once()
    checked.assert_not_awaited()
    http.request.assert_not_awaited()
