"""Real isolated Redis proofs: client observations never become generation authority."""
import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis
from services import kie_mcp_playback as playback, kie_video_mcp as service

PREVIEW='https://tempfile.aiquickdraw.com/wan26/fixture.mp4'
SAVED='https://cdn.everydayai.com.cn/personal/test/saved.mp4'


@pytest.fixture(scope='session')
def playback_redis_socket():
    binary=shutil.which('redis-server')
    if not binary:
        pytest.skip('Isolated Redis binary unavailable')
    with tempfile.TemporaryDirectory(prefix='kie-playback-',dir='/tmp') as root:
        sock=root+'/redis.sock'
        process=subprocess.Popen([binary,'--port','0','--unixsocket',sock,'--unixsocketperm','700',
            '--save','','--appendonly','no','--dir',root],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if Path(sock).exists():break
                if process.poll() is not None:raise AssertionError('Isolated Redis stopped')
                time.sleep(.02)
            else:raise AssertionError('Isolated Redis did not start')
            yield sock
        finally:
            process.terminate();process.wait(timeout=5)


@pytest.fixture
async def cache(playback_redis_socket,monkeypatch):
    client=Redis(unix_socket_path=playback_redis_socket,decode_responses=True)
    await client.flushdb()
    monkeypatch.setattr(playback.RedisClient,'get_client',AsyncMock(return_value=client))
    monkeypatch.setattr(playback,'get_settings',lambda:SimpleNamespace(kie_mcp_token='test-only-'+'x'*40))
    yield client
    await client.aclose()


def report(sequence=1,current=PREVIEW,assigned=None,ready=2,document_id='11111111-1111-4111-8111-111111111111',document_started_at_ms=1,**extra):
    return playback.PlaybackObservation(document_id=document_id,document_started_at_ms=document_started_at_ms,sequence=sequence,event='loadeddata',current_src=current,
        assigned_src=current if assigned is None else assigned,ready_state=ready,network_state=1,
        video_width=960,video_height=960,current_time=0.0,duration=5.0,paused=True,
        stage_state='ready',visibility='visible',**extra)


def task_store():
    row={'id':uuid4(),'source_urls':[PREVIEW],'archived_urls':[SAVED]}
    return row,SimpleNamespace(get=AsyncMock(return_value=row))


@pytest.mark.asyncio
async def test_same_original_preview_then_permanent_and_stale_reports_cannot_regress(cache):
    row,store=task_store();local=str(row['id'])
    desc=await playback.descriptor(local,'original')
    assert await playback.record(local,desc['capability'],report(),store)=={'accepted':True,'stale_or_duplicate':False,'needs_reload':False}
    before=await playback.inspect(local)
    assert before['original']['status']=='preview_loaded' and not before['original']['permanent_switch_observed']
    # Merely assigning the archived address while the decoder is on the preview is insufficient.
    await playback.record(local,desc['capability'],report(2,assigned=SAVED),store)
    assert (await playback.inspect(local))['original']['status']=='loading'
    await playback.record(local,desc['capability'],report(3,current=SAVED),store)
    result=await playback.inspect(local)
    assert result['original']['status']=='permanent_loaded'
    assert result['original']['permanent_switch_observed']
    assert result['original']['current_src']==SAVED
    late=await playback.record(local,desc['capability'],report(2),store)
    assert late['stale_or_duplicate'] and (await playback.inspect(local))['original']['current_src']==SAVED
    assert store.get.await_count==4  # Read-only task access, never reserve/bind/finish/create.


@pytest.mark.asyncio
async def test_redisplay_and_unbound_never_prove_original_changed(cache):
    row,store=task_store();local=str(row['id'])
    first=await playback.descriptor(local,'original')
    await playback.record(local,first['capability'],report(),store)
    for kind in ('original','redisplay','unbound'):
        desc=await playback.descriptor(local,kind)
        assert desc['player_id']!=first['player_id']
        await playback.record(local,desc['capability'],report(current=SAVED),store)
    result=await playback.inspect(local)
    assert result['original_player_id']==first['player_id']
    assert result['original']['status']=='preview_loaded' and not result['original']['permanent_switch_observed']
    assert result['redisplay']['status']=='permanent_loaded'
    assert result['unbound']['status']=='permanent_loaded'
    assert len(await cache.keys(playback.prefix(local)+'*'))==4


@pytest.mark.asyncio
async def test_absent_error_stale_and_storage_outage_are_not_loaded(cache,monkeypatch):
    row,store=task_store();local=str(row['id'])
    assert (await playback.inspect(local))['original']['status']=='not_observed'
    desc=await playback.descriptor(local,'original')
    await playback.record(local,desc['capability'],report(current=SAVED,media_error_code=2),store)
    assert (await playback.inspect(local))['original']['status']=='load_failed'
    key=playback.prefix(local)+':original:report'
    value=json.loads(await cache.get(key));value['received_at']=time.time()-121
    await cache.set(key,json.dumps(value))
    assert (await playback.inspect(local))['original']['status']=='stale'
    monkeypatch.setattr(playback.RedisClient,'get_client',AsyncMock(side_effect=ConnectionError('offline')))
    result=await playback.inspect(local)
    assert not result['observation_available'] and result['original']['status']=='unavailable'


@pytest.mark.asyncio
async def test_capability_is_task_instance_purpose_and_expiry_bound(cache,monkeypatch):
    local=str(uuid4());desc=await playback.descriptor(local,'original')
    assert playback.verify(local,desc['capability'])['player_id']==desc['player_id']
    for task,token in ((str(uuid4()),desc['capability']),(local,desc['capability']+'bad'),
                       (local,desc['capability'].replace('.original.','.redisplay.')),(local,'watch-token.signature')):
        with pytest.raises(ValueError):playback.verify(task,token)
    monkeypatch.setattr(playback.time,'time',lambda:desc['expires_at'])
    with pytest.raises(ValueError):playback.verify(local,desc['capability'])


@pytest.mark.asyncio
async def test_report_rejects_foreign_urls_and_query_tool_has_no_provider_calls(cache,monkeypatch):
    row,store=task_store();local=str(row['id']);desc=await playback.descriptor(local,'original')
    with pytest.raises(ValueError,match='does not belong'):
        await playback.record(local,desc['capability'],report(current='https://evil.example/secret.mp4'),store)
    monkeypatch.setattr(service,'store',store)
    provider=AsyncMock();monkeypatch.setattr(service,'kie_request',provider)
    await playback.record(local,desc['capability'],report(current=SAVED),store)
    result=await service.get_video_playback(local)
    assert result['original']['status']=='permanent_loaded'
    provider.assert_not_awaited()
    tool=next(t for t in await service.mcp.list_tools() if t.name=='report_video_playback')
    assert tool.meta['ui']['visibility']==['app'] and not tool.annotations.readOnlyHint


@pytest.mark.asyncio
async def test_document_reload_resets_transition_proof_and_late_old_document_is_ignored(cache):
    row,store=task_store();local=str(row['id']);desc=await playback.descriptor(local,'original')
    await playback.record(local,desc['capability'],report(10),store)
    await playback.record(local,desc['capability'],report(1,current=SAVED,
        document_id='22222222-2222-4222-8222-222222222222',document_started_at_ms=2),store)
    result=await playback.inspect(local)
    assert result['original']['status']=='permanent_loaded'
    assert not result['original']['permanent_switch_observed']
    late=await playback.record(local,desc['capability'],report(11),store)
    assert late['stale_or_duplicate']
    assert (await playback.inspect(local))['original']['current_src']==SAVED
