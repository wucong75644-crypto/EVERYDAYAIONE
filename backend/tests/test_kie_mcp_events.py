"""Push after commit, cross-reader wakeup, capability isolation and query fallback."""
import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from mcp import types

from services import kie_mcp_events as events, kie_mcp_task_flow as flow, kie_video_mcp as service
from tests.test_kie_mcp_task_flow import db_store, kie_pg_root, reserve


@pytest.fixture
def watch_settings(monkeypatch):
    config=SimpleNamespace(kie_mcp_token='private-test-account-key-'+'x'*40, kie_mcp_callback_base_url='https://example.com')
    monkeypatch.setattr(events,'get_settings',lambda:config)
    return config


def test_capability_is_scoped_expiring_and_never_contains_account_key(watch_settings, monkeypatch):
    local=str(uuid4());descriptor=events.watch_descriptor(local)
    assert descriptor['url']=='https://example.com/api/kie-mcp-watch/'+local
    assert watch_settings.kie_mcp_token not in json.dumps(descriptor)
    assert events.verify_watch(local,descriptor['token'])
    assert not events.verify_watch(uuid4(),descriptor['token'])
    assert not events.verify_watch(local,descriptor['token']+'tampered')
    monkeypatch.setattr(events.time,'time',lambda:descriptor['expires_at'])
    assert not events.verify_watch(local,descriptor['token'])


class Bus:
    def __init__(self):self.subscribers=[]
    def pubsub(self):
        bus=self
        class Subscriber:
            async def subscribe(self,channel):self.channel=channel;self.queue=asyncio.Queue();bus.subscribers.append(self)
            async def get_message(self,**kwargs):
                try:return await asyncio.wait_for(self.queue.get(),kwargs['timeout'])
                except TimeoutError:return None
            async def aclose(self):bus.subscribers.remove(self)
        return Subscriber()
    async def publish(self,channel,value):
        for subscriber in self.subscribers:
            if subscriber.channel==channel:subscriber.queue.put_nowait({'type':'message','data':value})


@pytest.mark.asyncio
async def test_committed_state_push_wakes_stream_and_wait_without_next_poll(db_store,monkeypatch):
    bus=Bus();monkeypatch.setattr(events.RedisClient,'get_client',AsyncMock(return_value=bus))
    monkeypatch.setattr(service,'store',db_store)
    row=await reserve(db_store);await db_store.bind(row['id'],'vendor-push')
    local=str(row['id']);updates=events.task_updates(local,db_store)
    assert (await anext(updates))['state']=='waiting'
    waiter=asyncio.create_task(service.wait_video_task(local,40))
    await asyncio.sleep(.03)
    claimed=await db_store.claim()
    # A fenced-out writer must neither change PostgreSQL nor notify clients.
    stale={**claimed,'lease_token':uuid4()}
    assert await db_store.finish(stale,state='fail') is None
    await db_store.finish(claimed,state='success',storage_state='stored',credits_consumed=20,archived_urls=['https://cdn.everydayai.com.cn/personal/test/video.mp4'])
    assert await asyncio.wait_for(anext(updates),.5) is None
    result=await asyncio.wait_for(anext(updates),.5)
    assert result['state']=='success'
    assert (await asyncio.wait_for(waiter,.5))['state']=='success'
    await updates.aclose()
    assert not bus.subscribers


@pytest.mark.asyncio
async def test_redis_outage_still_recovers_from_committed_snapshot(db_store,monkeypatch):
    monkeypatch.setattr(events.RedisClient,'get_client',AsyncMock(side_effect=ConnectionError('offline')))
    row=await reserve(db_store);await db_store.bind(row['id'],'vendor-fallback')
    updates=events.task_updates(str(row['id']),db_store)
    assert (await anext(updates))['state']=='waiting'
    claimed=await db_store.claim();await db_store.finish(claimed,state='fail')
    assert await asyncio.wait_for(anext(updates),2.5) is None
    assert (await anext(updates))['state']=='fail'
    await updates.aclose()


@pytest.mark.asyncio
async def test_watch_route_streams_without_cookie_or_account_credential(watch_settings,monkeypatch):
    from api.routes.kie_mcp_callback import router
    local=str(uuid4());token=events.watch_descriptor(local)['token']
    monkeypatch.setattr(flow,'store',SimpleNamespace(get=AsyncMock(return_value={'id':local})))
    async def updates(*args):yield {'local_task_id':local,'state':'success','storage_state':'stored'}
    monkeypatch.setattr(events,'task_updates',updates)
    app=FastAPI();app.include_router(router,prefix='/api')
    app.add_middleware(CORSMiddleware,allow_origins=['https://website.example'],allow_credentials=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://example.com') as client:
        url='/api/kie-mcp-watch/'+local
        assert (await client.post(url,content='invalid')).status_code==401
        assert (await client.post(url,content='x'*257)).status_code==413
        response=await client.post(url,content=token,headers={'Content-Type':'text/plain','Origin':'null'})
        assert response.status_code==200 and response.headers['access-control-allow-origin']=='*'
        assert response.headers['x-accel-buffering']=='no'
        assert 'event: status' in response.text and token not in response.text
        assert (await client.post('/api/kie-mcp-watch/'+str(uuid4()),content=token)).status_code==401


@pytest.mark.asyncio
async def test_watch_capability_only_in_ui_metadata(watch_settings,monkeypatch):
    local=str(uuid4())
    monkeypatch.setattr(service.mcp._tool_manager,'call_tool',AsyncMock(return_value={'local_task_id':local,'task_id':'vendor','state':'waiting','video_urls':[]}))
    handler=service.mcp._mcp_server.request_handlers[types.CallToolRequest]
    response=await handler(types.CallToolRequest(method='tools/call',params=types.CallToolRequestParams(name='get_video_task',arguments={'task_id':local})))
    result=response.root
    watch=result.meta['kie/task-watch']
    assert events.verify_watch(local,watch['token'])
    assert watch['token'] not in result.content[0].text
    assert watch['token'] not in json.dumps(result.structuredContent)


@pytest.mark.asyncio
async def test_real_redis_cross_client_push_is_read_after_database_commit(db_store,monkeypatch):
    import shutil
    import subprocess
    import tempfile
    from redis.asyncio import Redis
    if not shutil.which('redis-server'):
        pytest.skip('Isolated Redis binary unavailable')
    with tempfile.TemporaryDirectory(prefix='kie-events-',dir='/tmp') as root:
        socket=root+'/redis.sock'
        with open(root+'/redis.log','w') as log:
            process=subprocess.Popen(['redis-server','--port','0','--unixsocket',socket,'--save','','--appendonly','no'],stdout=log,stderr=log)
            reader=Redis(unix_socket_path=socket,decode_responses=True)
            writer=Redis(unix_socket_path=socket,decode_responses=True)
            try:
                for _ in range(100):
                    try:
                        await reader.ping();break
                    except ConnectionError:await asyncio.sleep(.02)
                    except Exception:await asyncio.sleep(.02)
                else:raise AssertionError('Isolated Redis unavailable')
                monkeypatch.setattr(events.RedisClient,'get_client',AsyncMock(return_value=reader))
                row=await reserve(db_store);await db_store.bind(row['id'],'real-redis-existing')
                stream=events.task_updates(str(row['id']),db_store)
                assert (await anext(stream))['state']=='waiting'
                # Publisher is a different Redis connection, as in a separate backend worker.
                monkeypatch.setattr(events.RedisClient,'get_client',AsyncMock(return_value=writer))
                saved=await db_store.finish(await db_store.claim(),state='fail',credits_consumed=0)
                assert saved['state']=='fail'
                assert await asyncio.wait_for(anext(stream),.5) is None
                assert (await anext(stream))['state']=='fail'
                await stream.aclose()
            finally:
                await reader.aclose();await writer.aclose()
                process.terminate();process.wait(timeout=5)


@pytest.mark.asyncio
async def test_callback_arriving_during_inflight_poll_is_not_delayed_again(db_store):
    row=await reserve(db_store);await db_store.bind(row['id'],'callback-race')
    claimed=await db_store.claim()
    await db_store.wake(row['id'],'callback-race')
    # A stale in-flight provider read must not overwrite the callback's immediate wakeup.
    await db_store.finish(claimed,state='waiting',delay_seconds=10)
    assert (await db_store.claim())['id']==row['id']
