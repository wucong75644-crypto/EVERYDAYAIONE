"""Real HTTP/JWT/tenant/idempotent admission and anchored PG history; no model IO."""
import asyncio
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from unittest.mock import AsyncMock

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from tests.test_chat_latency_chain_postgres import (
    latency_db, private_redis, continuation_db, children_db, operation_db,
    task_db, composition_db, ecom_db, isolated_db,
)


@pytest.fixture(scope='module')
def admission_db(latency_db):
    with psycopg.connect(latency_db) as c:
        c.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
        c.execute('''ALTER TABLE conversations ADD COLUMN IF NOT EXISTS title text DEFAULT '原会话',
          ADD COLUMN IF NOT EXISTS created_at timestamptz DEFAULT now(),
          ADD COLUMN IF NOT EXISTS updated_at timestamptz DEFAULT now(),
          ADD COLUMN IF NOT EXISTS context_summary text,
          ADD COLUMN IF NOT EXISTS context_summary_revision bigint DEFAULT 0,
          ADD COLUMN IF NOT EXISTS context_summary_through_revision bigint DEFAULT 0''')
        c.execute('ALTER TABLE messages ADD COLUMN IF NOT EXISTS task_id text, ADD COLUMN IF NOT EXISTS client_request_id text, ADD COLUMN IF NOT EXISTS knowledge_refs jsonb DEFAULT \'[]\'')
        c.execute((Path(__file__).parents[1]/'migrations/119_message_generation_idempotency.sql').read_text())
        c.execute('GRANT SELECT,INSERT,UPDATE ON message_generation_requests TO everydayai')
        c.execute((Path(__file__).parents[1]/'migrations/127_actor_tenant_rpc_contract.sql').read_text())
        c.execute('GRANT EXECUTE ON FUNCTION claim_message_generation_request(uuid,uuid,uuid,varchar,char,varchar,uuid), enqueue_generation_turn(jsonb,uuid,uuid,text,jsonb,uuid) TO everydayai')
    return latency_db


@pytest.mark.asyncio
@pytest.mark.parametrize('unified', [False, True], ids=['actor-only', 'unified'])
@pytest.mark.parametrize('recording', [False, True], ids=['text', 'recording'])
async def test_http_auth_tenant_admission_idempotency_and_real_anchored_history(admission_db, private_redis, monkeypatch, tmp_path, unified, recording):
    from api.routes.message import router
    from core.config import get_settings
    from core.database import get_db
    from core.local_db import LocalDBClient
    from core.exceptions import AppException
    from core.security import create_access_token
    from redis.asyncio import Redis
    from services.agent.observability.chat_lifecycle import capture_chat_lifecycle
    from services.handlers.context_snapshot import ContextAnchor, build_context_snapshot

    settings=get_settings().model_copy(update={'conversation_actor_web_enabled':not unified,
        'agent_task_execution_enabled':unified, 'agent_task_model_directed_enabled':True,
        'conversation_actor_worker_enabled':True,
        'skill_catalog_enabled':False,'skill_runtime_enabled':False,
        'knowledge_derivation_enabled':False,'knowledge_default_scope_enabled':False})
    monkeypatch.setattr('core.config.get_settings',lambda:settings)
    monkeypatch.setattr('core.config.settings',settings)
    redis=Redis.from_url(private_redis,decode_responses=True)
    for _ in range(100):
        try:
            await redis.ping();break
        except Exception:await asyncio.sleep(.01)
    else:pytest.fail('private Redis unavailable')
    monkeypatch.setattr('core.redis.RedisClient.get_client',AsyncMock(return_value=redis))
    actor,other,conv,old,old_turn=[str(uuid4()) for _ in range(5)]
    with psycopg.connect(admission_db) as c:
        c.execute('INSERT INTO users(id,credits) VALUES(%s,100),(%s,100)',(actor,other))
        c.execute("INSERT INTO conversations(id,user_id,scope_type,scope_id,source,context_revision) VALUES(%s,%s,'user',%s,'web',1)",(conv,actor,actor))
        c.execute("INSERT INTO messages(id,conversation_id,role,content,status,turn_id,context_revision,message_kind) VALUES(%s,%s,'assistant',%s,'completed',%s,1,'conversation')",(old,conv,json.dumps([{'type':'text','text':'必须保留的已有成果'}]),old_turn))
    dsn=psycopg.conninfo.make_conninfo(admission_db,user='everydayai',options=f'-c app.actor_user_id={actor} -c app.access_kind=runtime')
    from core.db_scope import ScopedDatabaseClient, DatabaseScope, DatabaseAccessKind
    db=ScopedDatabaseClient(LocalDBClient(dsn,min_size=1,max_size=3),DatabaseScope(actor,None,DatabaseAccessKind.RUNTIME))
    app=FastAPI();app.include_router(router,prefix='/api')
    if recording:
        from api.routes.audio import router as audio_router
        from tests.test_chat_audio_33b import recording_bytes
        app.include_router(audio_router,prefix='/api')
        settings.audio_storage_root = str(tmp_path)
        monkeypatch.setattr('services.audio_service.get_settings',lambda: settings)
    app.dependency_overrides[get_db]=lambda:db
    @app.exception_handler(AppException)
    async def failure(_request,error):return JSONResponse(status_code=error.status_code,content={'code':error.code})
    trace=[];timings={}
    body={'generation_type':'chat','model':'qwen3.8-flash','content':[{'type':'text','text':'你是谁？'}],
        'client_request_id':str(uuid4()),'client_task_id':str(uuid4()),'assistant_message_id':str(uuid4())}
    url=f'/api/conversations/{conv}/messages/generate'
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1') as client:
            denied=await client.post(url,json=body);assert denied.status_code==401
            headers={'Authorization':'Bearer '+create_access_token({'sub':actor})}
            wrong=await client.post(url,json=body,headers={**headers,'X-Org-Id':str(uuid4())});assert wrong.status_code==403
            if recording:
                audio = recording_bytes()
                upload = await client.post('/api/audio/upload', headers=headers, files={'file': ('voice.wav', audio, 'audio/wav')})
                assert upload.status_code == 200, upload.text
                recording_url = upload.json()['audio_url']
                private = '/api' + recording_url
                assert (await client.get(private, headers=headers)).content == audio
                assert (await client.get(private, headers={'Authorization':'Bearer '+create_access_token({'sub':other})})).status_code == 404
                body.update(model='gemini-2.5-flash', content=[{'type':'audio','url':recording_url,'duration':3}])
            with capture_chat_lifecycle(trace):
                start=perf_counter();first=await client.post(url,json=body,headers=headers);timings['http_accept_ms']=round((perf_counter()-start)*1000,3)
                assert first.status_code==200,first.text
                start=perf_counter();repeat=await client.post(url,json=body,headers=headers);timings['http_replay_ms']=round((perf_counter()-start)*1000,3)
                assert repeat.status_code==200 and repeat.json()==first.json(),repeat.text
            # A lost reply is reconciled without replaying the POST or starting another task.
            receipt_url = f'/api/conversations/{conv}/messages/receipt'
            ids = {k: body[k] for k in ('client_request_id', 'client_task_id', 'assistant_message_id')}
            async def receipt(**changes):
                reply = await client.get(receipt_url, params={**ids, **changes}, headers=headers)
                assert reply.status_code == 200, reply.text
                assert reply.headers['cache-control'] == 'no-store'
                return reply.json()
            assert (await client.get(receipt_url, params=ids)).status_code == 401
            unauthorized = await client.get(receipt_url, params=ids, headers={
                'Authorization': 'Bearer '+create_access_token({'sub': other})})
            assert unauthorized.status_code in (403, 404)
            wrong_org = await client.get(receipt_url, params=ids, headers={**headers, 'X-Org-Id': str(uuid4())})
            assert wrong_org.status_code == 403
            other_conv = str(uuid4())
            with psycopg.connect(admission_db) as c:
                c.execute("INSERT INTO conversations(id,user_id,scope_type,scope_id,source,context_revision) "
                          "VALUES(%s,%s,'user',%s,'web',1)", (other_conv, actor, actor))
            different = await client.get(f'/api/conversations/{other_conv}/messages/receipt', params=ids, headers=headers)
            assert different.status_code == 200 and different.json() == {'status': 'unknown'}
            for key in ids:
                assert await receipt(**{key: str(uuid4())}) == {'status': 'unknown'}
            for _ in range(2):
                assert await receipt() == {
                    'status': 'accepted', 'task_id': first.json()['task_id'],
                    'assistant_message_id': first.json()['assistant_message']['id'],
                    'user_message_id': first.json()['user_message']['id'],
                }
            with psycopg.connect(admission_db) as c:
                assert c.execute('SELECT count(*) FROM message_generation_requests WHERE conversation_id=%s',
                                 (conv,)).fetchone()[0] == 1
                tasks=c.execute('SELECT * FROM tasks WHERE conversation_id=%s',(conv,)).fetchall();assert len(tasks)==1
                names=[d.name for d in c.execute('SELECT * FROM tasks LIMIT 0').description]
                task=dict(zip(names,tasks[0]))
                assert task['delivery_context']['actor'] is True
                assert task['delivery_context']['task_protocol'] == ('model_directed' if unified else 'legacy')
                assert c.execute('SELECT count(*) FROM messages WHERE conversation_id=%s',(conv,)).fetchone()[0]==3
                assert c.execute('SELECT credits FROM users WHERE id=%s',(actor,)).fetchone()[0]==100
            anchor=ContextAnchor(str(task['id']),conv,str(task['turn_id']),str(task['input_message_id']),task['base_context_revision'],str(task['context_through_message_id']) if task['context_through_message_id'] else None,None)
            start=perf_counter();snapshot=await build_context_snapshot(db,anchor,'你是谁？');timings['real_history_snapshot_ms']=round((perf_counter()-start)*1000,3)
            assert '必须保留的已有成果' in json.dumps(snapshot.history_messages,ensure_ascii=False)
            assert '你是谁？' not in json.dumps(snapshot.history_messages,ensure_ascii=False)
            assert snapshot.anchor.input_message_id==first.json()['user_message']['id']
            if recording:
                assert first.json()['user_message']['content'][0]['type'] == 'audio'
                original = json.loads(snapshot.input_content) if isinstance(snapshot.input_content, str) else snapshot.input_content
                assert original == body['content']
                assert recording_url not in json.dumps(trace)
            assert len([r for r in trace if r['phase']=='enqueue.persisted'])==1
            destination=Path(__import__('os').getenv('CHAT_HTTP_EVIDENCE_DIR',tmp_path));destination.mkdir(parents=True,exist_ok=True)
            (destination/'http-admission.json').write_text(json.dumps({'scope':'local actual router/JWT/tenant/limit/idempotency/PG enqueue/history; model not called','timings':timings,'trace':trace},ensure_ascii=False,indent=2))
            # Simulate a control receipt and terminal or expired states in the isolated database.
            for status, code, lifetime, expected in (
                ('completed', 200, 60, {'status': 'accepted', 'kind': 'control'}),
                ('processing', None, 60, {'status': 'unknown'}),
                ('failed', 500, 60, {'status': 'unknown'}),
                ('completed', 200, -60, {'status': 'unknown'}),
            ):
                with psycopg.connect(admission_db) as c:
                    c.execute("""UPDATE message_generation_requests
                                 SET response_body='{"kind":"control"}',user_message_id=NULL,
                                     status=%s,response_status=%s,expires_at=now()+make_interval(secs=>%s)
                                 WHERE conversation_id=%s""", (status, code, lifetime, conv))
                assert await receipt() == expected
            await check_replay_source(client, conv, headers, body, first.json(), admission_db, task, other)
    finally:
        db.close();await redis.aclose()


async def check_replay_source(client, conv, headers, body, first, dsn, task, other):
    from core.security import create_access_token
    origin = first['user_message']['id']
    reply = first['assistant_message']['id']
    base = f'/api/conversations/{conv}/messages'
    source_url = f'{base}/{reply}/source'
    with psycopg.connect(dsn) as c:
        followup = str(uuid4())
        c.execute("INSERT INTO messages(id,conversation_id,role,content,status,turn_id,message_kind) "
                  "VALUES(%s,%s,'user',%s,'completed',%s,'conversation')",
                  (followup, conv, json.dumps(body['content']), str(uuid4())))
        c.execute("UPDATE messages SET status='completed' WHERE id=%s", (reply,))
        c.execute("UPDATE tasks SET status='completed' WHERE id=%s", (task['id'],))
    foreign = await client.get(source_url, headers={'Authorization': 'Bearer ' + create_access_token({'sub': other})})
    assert foreign.status_code in (403, 404)
    source = await client.get(source_url, headers=headers)
    assert source.status_code == 200, source.text
    assert source.json() == {'id': origin, 'turn_id': str(task['turn_id'])}
    assert source.headers['cache-control'] == 'no-store'

    def new_request():
        return {**body, 'operation': 'regenerate', 'original_message_id': reply,
                'params': {'_reply_source': {'id': origin, 'turn': str(task['turn_id'])}},
                'assistant_message_id': str(uuid4()), 'client_task_id': str(uuid4()),
                'client_request_id': str(uuid4())}

    for changes in ({'params': {'_reply_source': {'id': followup}}},
                    {'content': [{'type':'text','text':'改动原文'}]},
                    {'operation': 'retry'}):
        attempt = {**new_request(), **changes}
        refused = await client.post(base+'/generate', json=attempt, headers=headers)
        assert refused.status_code == 409, refused.text
    with psycopg.connect(dsn) as c:
        assert c.execute('SELECT count(*) FROM messages WHERE conversation_id=%s',(conv,)).fetchone()[0] == 4
        assert c.execute('SELECT count(*) FROM tasks WHERE conversation_id=%s',(conv,)).fetchone()[0] == 1
    attempt = new_request()
    again = await client.post(base+'/generate', json=attempt, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()['user_message']['id'] not in (origin, followup)
    assert again.json()['assistant_message']['id'] == attempt['assistant_message_id']
    assert again.json()['user_message']['turn_id'] != source.json()['turn_id']
    duplicate = await client.post(base+'/generate', json=attempt, headers=headers)
    assert duplicate.json() == again.json()
    with psycopg.connect(dsn) as c:
        assert c.execute('SELECT count(*) FROM tasks WHERE conversation_id=%s',(conv,)).fetchone()[0] == 2
        assert c.execute('SELECT count(*) FROM messages WHERE conversation_id=%s',(conv,)).fetchone()[0] == 6

    # Older replies may have a turn but no explicit reply ID. Prove
    # uniqueness from stored rows even if a page only showed one candidate.
    legacy = str(uuid4())
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO messages(id,conversation_id,role,content,status,turn_id,message_kind) "
                  "VALUES(%s,%s,'assistant','[]','completed',%s,'conversation')",
                  (legacy, conv, task['turn_id']))
    legacy_url = f'{base}/{legacy}/source'
    resolved = await client.get(legacy_url, headers=headers)
    assert resolved.status_code == 200 and resolved.json() == source.json()
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO messages(id,conversation_id,role,content,status,turn_id,message_kind) "
                  "VALUES(%s,%s,'user',%s,'completed',%s,'conversation')",
                  (str(uuid4()), conv, json.dumps(body['content']), task['turn_id']))
    ambiguous = await client.get(legacy_url, headers=headers)
    assert ambiguous.status_code == 409
    # The explicit original still has a single target after the ambiguity.
    assert (await client.get(source_url, headers=headers)).json() == source.json()
