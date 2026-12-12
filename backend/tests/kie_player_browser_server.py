"""Loopback MCP create-to-player proof. Real create tool, simulated provider; no KIE/OSS network."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
import uvicorn

from services import kie_video_mcp as service, kie_mcp_task_flow as flow, kie_mcp_playback as playback
from services.kie_mcp_task_store import TaskStore
from services.kie_mcp_archive import ArchiveFailure

root=os.environ['KIE_FLOW_TEST_PG_ROOT']
assert root.startswith('/tmp/kie-flow-pg.')
preview=os.environ['KIE_PLAYER_PREVIEW_URL'];saved_url=os.environ['KIE_PLAYER_SAVED_URL']
proof={case:{'provider_posts':0,'provider_gets':0,'archive_attempts':0,'actual_kie_network_requests':0} for case in ('success','failure','validation')}
fixture_dir=Path(os.environ['KIE_PLAYER_FIXTURE_DIR'])

class LocalCache:
    def __init__(self):self.values={}
    async def get(self,key):return self.values.get(key)
    async def set(self,key,value,nx=False):
        if nx and key in self.values:return False
        self.values[key]=value;return True

async def provider(method,path,**kwargs):
    if method=='POST':
        case='failure' if kwargs['json']['input']['prompt'].startswith('failure') else 'success'
        proof[case]['provider_posts']+=1
        await asyncio.sleep(3)  # Placeholder must mount before creation returns.
        return {'taskId':'simulated-browser-'+case}
    task_id=kwargs['params']['taskId'];case=task_id.rsplit('-',1)[-1]
    proof[case]['provider_gets']+=1
    if case=='failure':
        return {'taskId':task_id,'state':'fail','failCode':'400','failMsg':'Content policy rejected the request.','creditsConsumed':0}
    return {'taskId':task_id,'state':'success','creditsConsumed':63,
            'resultJson':json.dumps({'resultUrls':[preview]})}

@asynccontextmanager
async def lifespan(app):
    async with AsyncConnectionPool(conninfo=f'host={root} dbname=postgres user=everydayai',kwargs={'row_factory':dict_row},open=False) as pool:
        flow.store=service.store=TaskStore(pool)
        service.get_settings=lambda:SimpleNamespace(kie_mcp_token='local-browser-test-only-'+'x'*40,kie_mcp_callback_base_url='https://example.invalid')
        service.kie_request=provider
        playback.get_settings=service.get_settings
        cache=LocalCache()
        if os.environ.get('KIE_PLAYBACK_REDIS_SOCKET'):
            from redis.asyncio import Redis
            cache=Redis(unix_socket_path=os.environ['KIE_PLAYBACK_REDIS_SOCKET'],decode_responses=True)
        async def get_cache():return cache
        service.RedisClient.get_client=get_cache
        app.state.jobs=[];app.state.preview_decoded=asyncio.Event()
        async with service.mcp.session_manager.run():yield
        for job in app.state.jobs:job.cancel()
        await asyncio.gather(*app.state.jobs,return_exceptions=True)
        if os.environ.get('KIE_PLAYBACK_REDIS_SOCKET'):await cache.aclose()

async def host(request):return HTMLResponse((fixture_dir/'host.html').read_text())
async def js(request):return Response((fixture_dir/'host.js').read_bytes(),media_type='text/javascript')
async def info(request):return JSONResponse(proof[request.query_params.get('scenario','success')])

async def rpc(request):
    message=await request.json()
    assert message['method'] in ('initialize','notifications/initialized','tools/list','resources/read','tools/call')
    if message['method']=='tools/call':assert message['params']['name'] in ('create_video','get_video_task','report_video_playback','get_video_playback')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service.authenticated_app),base_url='http://local-mcp') as client:
        response=await client.post('/',json=message,headers={'Authorization':'Bearer '+service.get_settings().kie_mcp_token,'Accept':'application/json, text/event-stream'})
    if message['method']=='tools/call' and message['params']['name']=='create_video':
        result=response.json()['result']
        if not result.get('isError'):
            created=json.loads(result['content'][0]['text'])
            case='failure' if message['params']['arguments']['prompt'].startswith('failure') else 'success'
            if 'local_task_id' not in proof[case]:
                proof[case]['local_task_id']=created['local_task_id']
                request.app.state.jobs.append(asyncio.create_task(run_worker(created['local_task_id'],case,request.app.state.preview_decoded)))
    return Response(response.content,status_code=response.status_code,media_type='application/json')

async def run_worker(local_id,case,preview_decoded):
    async def archiver(*args):
        proof[case]['archive_attempts']+=1
        if proof[case]['archive_attempts']==1:await asyncio.wait_for(preview_decoded.wait(),60)
        if proof[case]['archive_attempts']<=3:raise ArchiveFailure('upload',TimeoutError('injected test timeout'))
        await asyncio.sleep(5)
        return [saved_url]
    await asyncio.sleep(1)
    for _ in range(1 if case=='failure' else 4):
        # Test-only acceleration of independently tested production backoff.
        await flow.store.query('UPDATE public.kie_mcp_video_tasks SET next_check_at=now() WHERE id::text=%s RETURNING id',(local_id,))
        await flow.advance(await flow.store.claim(),provider,archiver)
        await asyncio.sleep(1)
    saved=await flow.store.get(local_id)
    proof[case].update(finished=True,credits_consumed=float(saved['credits_consumed']),state=saved['state'])

async def preview_ready(request):
    request.app.state.preview_decoded.set();return JSONResponse({'ok':True})

app=Starlette(routes=[Route('/',host),Route('/host.js',js),Route('/info',info),Route('/rpc',rpc,methods=['POST']),Route('/preview-decoded',preview_ready,methods=['POST'])],lifespan=lifespan)
if __name__=='__main__':uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[1]),log_level='warning')
