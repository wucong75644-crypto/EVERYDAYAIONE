import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from loguru import logger

from services import kie_mcp_task_flow as flow
from services.kie_mcp_archive import ArchiveFailure, archive_failure, failure_state
from tests.test_kie_mcp_task_flow import db_store, kie_pg_root, reserve, provider_record
from tests.test_task_execution_video_storage import storage


@pytest.mark.parametrize('stage,error,code,retryable', [
    ('download', httpx.ReadTimeout('secret URL'), 'timeout', True),
    ('upload', TimeoutError('ACK lost'), 'timeout', True),
    ('validation', ValueError('invalid receipt'), 'validation_failed', False),
    ('upload', RuntimeError('network'), 'io_failure', True),
    ('lookup', RuntimeError('network'), 'io_failure', True)])
def test_archive_failure_is_classified_without_leaking_source_or_credentials(stage, error, code, retryable):
    result = archive_failure(ArchiveFailure(stage, error))
    assert result['stage']==stage and result['code']==code and result['retryable']==retryable
    assert 'secret' not in str(result) and 'ACK lost' not in str(result)


@pytest.mark.parametrize('status,stage,code', [(403,'download','source_access_denied'), (404,'download','source_unavailable'),
                                             (403,'upload','storage_access_denied'), (503,'upload','remote_service_unavailable')])
def test_http_archive_errors(status, stage, code):
    response = httpx.Response(status, request=httpx.Request('GET','https://example.com'))
    error = httpx.HTTPStatusError('sensitive URL', request=response.request, response=response)
    assert archive_failure(ArchiveFailure(stage,error))['code']==code


def test_archive_backoff_and_alert_threshold_cooldown_and_recovery():
    from services.kie_mcp_archive import recovered_state
    from core.error_alert_sink import _is_critical
    now = datetime.now(timezone.utc)
    state = {}
    delays=[]
    for n in range(1,4):
        state,delay,emit=failure_state(state, ArchiveFailure('upload',TimeoutError()), now+timedelta(seconds=n))
        delays.append(delay)
        assert emit == (n==3)
    assert 15<=delays[0]<=20 and 30<=delays[1]<=35 and 60<=delays[2]<=65
    state,_,emit=failure_state(state,TimeoutError(),now+timedelta(minutes=2))
    assert not emit and state['alert']['active']
    assert _is_critical('ERROR','KIE_VIDEO_ARCHIVE_ALERT | stage=upload code=timeout')
    state,_,emit=failure_state(state,TimeoutError(),now+timedelta(minutes=31))
    assert emit
    recovered=recovered_state(state)
    assert recovered['alert']['active'] is False and recovered['alert']['resolved_at']


@pytest.mark.asyncio
async def test_preview_is_committed_before_archive_finishes_without_second_provider_request(db_store, monkeypatch):
    monkeypatch.setattr(flow,'store',db_store)
    row=await reserve(db_store)
    await db_store.bind(row['id'],'vendor-123')
    entered,release=asyncio.Event(),asyncio.Event()
    async def archiver(*_):
        entered.set();await release.wait()
        return ['https://cdn.everydayai.com.cn/personal/test/video.mp4']
    request=AsyncMock(return_value=provider_record(row))
    running=asyncio.create_task(flow.advance(await db_store.claim(),request,archiver))
    try:
        await asyncio.wait_for(entered.wait(),5)
        preview=flow.task_view(await db_store.get(str(row['id'])))
        assert preview['state']=='success' and preview['storage_state']=='pending'
        assert preview['video_urls']==['https://vendor.example/result.mp4']
        assert await db_store.claim() is None  # Lease prevents concurrent copying while preview is public.
    finally:
        release.set();await running
    saved=flow.task_view(await db_store.get(str(row['id'])))
    assert saved['storage_state']=='stored' and saved['credits_consumed']==63
    assert [c.args[0] for c in request.await_args_list]==['GET']


@pytest.mark.asyncio
async def test_repeated_archive_failure_alerts_once_and_recovers_without_any_generation(db_store,monkeypatch):
    monkeypatch.setattr(flow,'store',db_store)
    row=await reserve(db_store)
    await db_store.bind(row['id'],'vendor-123')
    request=AsyncMock(return_value=provider_record(row))
    archiver=AsyncMock(side_effect=ArchiveFailure('upload',TimeoutError()))
    logs=[];sink=logger.add(lambda m:logs.append(m.record['message']),level='ERROR')
    try:
        for _ in range(4):
            await db_store.query('UPDATE public.kie_mcp_video_tasks SET next_check_at=now() WHERE id=%s RETURNING id',(row['id'],))
            await flow.advance(await db_store.claim(),request,archiver)
        saved=flow.task_view(await db_store.get(str(row['id'])))
        assert saved['archive_recovery']['attempts']==4
        assert saved['archive_recovery']['alert']['active']
        assert saved['storage_next_retry_at']
        assert len([m for m in logs if m.startswith('KIE_VIDEO_ARCHIVE_ALERT')])==1
        await db_store.query('UPDATE public.kie_mcp_video_tasks SET next_check_at=now() WHERE id=%s RETURNING id',(row['id'],))
        await flow.advance(await db_store.claim(),request,AsyncMock(return_value=['https://oss.example/video.mp4']))
        recovered=flow.task_view(await db_store.get(str(row['id'])))
        assert recovered['archive_recovery']['alert']['active'] is False
        assert recovered['storage_next_retry_at'] is None and recovered['credits_consumed']==63
        assert request.await_count==1 and request.await_args.args[0]=='GET'
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
async def test_lost_oss_ack_recovers_owned_bytes_and_tracks_stages(monkeypatch):
    from services.handlers.native_video_storage import persist
    task,oss,objects=storage();stages=[]
    put=oss.bucket.put_object.side_effect
    def lost(*args,**kwargs):
        put(*args,**kwargs);raise TimeoutError('ACK lost')
    oss.bucket.put_object.side_effect=lost
    with pytest.raises(TimeoutError):
        await persist(oss,task,'https://provider.invalid/video',stage_hook=stages.append)
    assert stages[-1]=='upload'
    result=await persist(oss,task,'https://provider.invalid/expired',stage_hook=stages.append)
    assert result['size']>0 and stages[-1]=='validation'
    oss.bucket.put_object.assert_called_once();oss._downloader.download.assert_awaited_once()
