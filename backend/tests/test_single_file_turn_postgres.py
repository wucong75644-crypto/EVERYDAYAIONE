"""Socket-only transaction tests of the original queue plus the single-file gate."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import getpass
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401

M = Path(__file__).parents[1] / 'migrations'
UP = (M / '415_single_file_turn.sql').read_text()
DOWN = (M / 'rollback/415_single_file_turn_rollback.sql').read_text()


@pytest.fixture(scope='module')
def single_db(postgres_socket):
    dsn = psycopg.conninfo.make_conninfo(host=postgres_socket, user=getpass.getuser(), dbname='postgres')
    with psycopg.connect(dsn) as c:
        c.execute("""CREATE ROLE everydayai; CREATE ROLE everydayai_owner; CREATE ROLE everydayai_worker;
           GRANT CREATE ON SCHEMA public TO everydayai,everydayai_owner;
           CREATE EXTENSION "uuid-ossp"; SET LOCAL ROLE everydayai;""")
        schema = (M.parent / 'tests/fixtures/chat_image_lifecycle_schema.sql').read_text()
        c.execute(schema[schema.index('CREATE TABLE users'):schema.index('GRANT USAGE')])
        c.execute("""ALTER TABLE tasks ADD client_task_id text, ADD placeholder_created_at timestamptz,
                     ADD execution_mode text DEFAULT 'serial', ADD context_through_message_id uuid;
                     ALTER TABLE messages ADD is_error bool, ADD turn_id uuid, ADD reply_to_message_id uuid;
                     ALTER TABLE conversations ADD source text DEFAULT 'web', ADD last_closed_message_id uuid;
                     CREATE TABLE org_member_assignments(user_id uuid,org_id uuid,is_primary bool,perm_version bigint);""")
        for no in (119,121,127,139,277):
            c.execute(next(M.glob(str(no)+'_*.sql')).read_text())
        c.execute(UP)
        c.execute(UP)
        c.execute(DOWN)
        c.execute(DOWN)
        c.execute(UP)
        code_only = (M / '417_single_file_code_only.sql').read_text()
        revert = (M / 'rollback/417_single_file_code_only_rollback.sql').read_text()
        permissions = """SELECT proowner, proacl, prosecdef, proconfig FROM pg_proc
                         WHERE oid='public.claim_single_file_operation_v1(uuid,uuid,uuid,uuid,text)'::regprocedure"""
        expected = c.execute(permissions).fetchone()
        for migration in (code_only, code_only, revert, revert, code_only):
            c.execute(migration)
            assert c.execute(permissions).fetchone() == expected
    return dsn


def session(f):
    c=psycopg.connect(f['dsn'])
    c.execute('SET LOCAL ROLE everydayai')
    c.execute("SELECT set_config('app.actor_user_id',%s,true),set_config('app.org_id',%s,true)",(f['u'],f['org'] or ''))
    return c


def request(c,f):
    return c.execute('SELECT claim_single_file_request_v1(%s,%s,%s,%s,%s,%s,%s,%s)',
                     (f['org'],f['u'],f['c'],'key',f['fp'],'client',f['o'],f['ref'])).fetchone()[0]


def seed(dsn,org=None):
    u,cid,i,o,t,turn=[str(uuid4()) for _ in range(6)]
    f=dict(u=u,c=cid,i=i,o=o,t=t,turn=turn,org=org,dsn=dsn,fp='a'*64,ref='fref1_example')
    with session(f) as c:
        c.execute("INSERT INTO users(id,credits) VALUES (%s,1)",(u,))
        if org:
            c.execute("INSERT INTO organizations(id) VALUES (%s)",(org,))
            c.execute("INSERT INTO org_members(org_id,user_id) VALUES (%s,%s)",(org,u))
            c.execute("INSERT INTO org_member_assignments VALUES(%s,%s,true,1)",(u,org))
        c.execute("INSERT INTO conversations(id,user_id,org_id) VALUES(%s,%s,%s)",(cid,u,org))
        r=request(c,f)
        assert r['outcome']=='claimed'
        c.execute("""INSERT INTO messages(id,conversation_id,org_id,role,content,status)
                     VALUES(%s,%s,%s,'user','[]','completed'),(%s,%s,%s,'assistant','[]','pending')""",
                  (i,cid,org,o,cid,org))
    f['grant']=dict(request_id=r['request_id'],input_revision=0,resource_id=f['ref'],resource_version='b'*64,
                    workspace_owner_id=u,authority_version=1,expires_at=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat())
    f['data']=dict(id=t,user_id=u,org_id=org,conversation_id=cid,external_task_id='client',client_task_id='client',
                   assistant_message_id=o,placeholder_message_id=o,request_params={'workspace_mode':'single_file_v1'})
    return f


def submit(f):
    with session(f) as c:
        return c.execute("SELECT enqueue_single_file_turn_v1(%s,%s,%s,'serial',%s,%s,%s)",
                         (Jsonb(f['data']),f['i'],f['turn'],Jsonb(dict(actor=True,channel='web',workspace_mode='single_file_v1')),
                          f['org'],Jsonb(f['grant']))).fetchone()[0]


def rpc(c,f,name,*args):
    params=(f['t'],f['u'],f['org'],*args)
    return c.execute('SELECT '+name+'('+','.join(['%s']*len(params))+')',params).fetchone()[0]


def test_retired_tool_cannot_claim_original(single_db):
    f = seed(single_db)
    submit(f)
    with session(f) as c:
        claim = c.execute("SELECT claim_next_single_file_turn_v1(%s)", (f['c'],)).fetchone()[0]
        token = claim['execution_token']
        c.execute("SELECT begin_tool_invocation(%s,%s,%s,%s,'old','file_analyze',%s)",
                  (f['t'], f['c'], f['turn'], token, 'a'*64))
        assert rpc(c, f, 'claim_single_file_operation_v1', token, 'old')['outcome'] == 'unavailable'
        assert c.execute("SELECT single_file_started_at FROM tool_invocations WHERE task_id=%s",
                         (f['t'],)).fetchall() == [(None,)]


def test_duplicate_revoke_and_lease(single_db):
    f=seed(single_db)
    with ThreadPoolExecutor(2) as workers:
        receipts=list(workers.map(submit,[f,f]))
    assert sorted(row['already_enqueued'] for row in receipts)==[False,True]
    with session(f) as c:
        assert c.execute("SELECT claim_next_serial_generation_turn(%s)",(f['c'],)).fetchone()[0]['outcome']=='single_file_v1'
        claim=c.execute("SELECT claim_next_single_file_turn_v1(%s)",(f['c'],)).fetchone()[0]
        assert claim['outcome']=='claimed'
        token=claim['execution_token']
        c.execute("SELECT begin_tool_invocation(%s,%s,%s,%s,'call','code_execute',%s)",(f['t'],f['c'],f['turn'],token,'a'*64))
        assert rpc(c,f,'claim_single_file_operation_v1',token,'call')['outcome']=='claimed'
        assert rpc(c,f,'claim_single_file_operation_v1',token,'call')['outcome']=='duplicate'
        assert rpc(c,f,'store_single_file_result_v1',token,'private')['outcome']=='stored'
        assert rpc(c,f,'read_single_file_result_v1')['outcome']=='unavailable'
        c.execute("UPDATE tasks SET status='completed' WHERE id=%s",(f['t'],))
        assert rpc(c,f,'read_single_file_result_v1')['result_text']=='private'
        c.execute("DELETE FROM message_generation_requests WHERE id=%s",(f['grant']['request_id'],))
        assert request(c,f)['outcome']=='admitted'
        assert request(c,dict(f,fp='c'*64))['outcome']=='fingerprint_mismatch'
        assert rpc(c,f,'revoke_single_file_grant_v1')['outcome']=='revoked'
        assert rpc(c,f,'read_single_file_grant_v1')['outcome']=='unavailable'
        assert rpc(c,f,'read_single_file_result_v1')['outcome']=='unavailable'
    with pytest.raises(psycopg.Error,match='COMPATIBLE_RUNTIME_REQUIRED'), psycopg.connect(single_db) as c:
        c.execute(DOWN)


def test_owner_scope_version_conflict_and_revocation_are_permanent(single_db):
    f=seed(single_db,str(uuid4()))
    submit(f)
    with session(f) as c:
        before=rpc(c,f,'read_single_file_grant_v1')
        assert before['outcome']=='active' and 'result_text' not in before
    submit(dict(f,grant=dict(f['grant'],expires_at='2099-01-01T00:00:00+00:00')))
    for field,value in [('resource_id','fref1_other'),('resource_version','c'*64),('authority_version',2)]:
        with pytest.raises(psycopg.Error,match='REPLAY_CONFLICT'):
            submit(dict(f,grant=dict(f['grant'],**{field:value})))
    with session(f) as c:
        assert rpc(c,f,'read_single_file_grant_v1')['expires_at']==before['expires_at']
        assert rpc(c,dict(f,org=None),'read_single_file_grant_v1')['outcome']=='unavailable'
        c.execute('UPDATE org_member_assignments SET perm_version=2 WHERE user_id=%s',(f['u'],))
        c.execute('UPDATE org_member_assignments SET perm_version=1 WHERE user_id=%s',(f['u'],))
        assert rpc(c,f,'read_single_file_grant_v1')['outcome']=='unavailable'
        assert c.execute('SELECT claim_next_single_file_turn_v1(%s)',(f['c'],)).fetchone()[0]['outcome']=='unavailable'


def test_failed_enqueue_rolls_back_grant_and_mode_cannot_be_removed(single_db):
    f=seed(single_db)
    with pytest.raises(psycopg.Error):
        submit(dict(f,turn=None))
    with session(f) as c:
        assert c.execute('SELECT count(*) FROM single_file_turn_grants WHERE task_id=%s',(f['t'],)).fetchone()[0]==0
    submit(f)
    for sql,args in [
        ("UPDATE tasks SET workspace_mode='ordinary' WHERE id=%s",(f['t'],)),
        ("UPDATE tasks SET delivery_context='{}', request_params='{}' WHERE id=%s",(f['t'],)),
        ("UPDATE tasks SET request_params=request_params || '{\"content\":\"other\"}' WHERE id=%s",(f['t'],)),
        ("UPDATE tasks SET model_id='other' WHERE id=%s",(f['t'],)),
        ("UPDATE messages SET content='[{}]' WHERE id=%s",(f['o'],)),
        ("INSERT INTO messages(id,conversation_id,role,content) VALUES(%s,%s,'user','[]')",(uuid4(),f['c'])),
        ("SELECT enqueue_generation_turn(%s,%s,%s,'serial','{}')",(Jsonb(f['data']),f['i'],f['turn'])),
        ("DELETE FROM single_file_turn_grants WHERE task_id=%s",(f['t'],)),
    ]:
        with pytest.raises(psycopg.Error,match='SINGLE_FILE_'), session(f) as c:
            c.execute(sql,args)


@pytest.mark.asyncio
async def test_scoped_web_admission_and_status_only_replay(single_db,monkeypatch):
    from core.local_db import LocalDBClient
    from services.handlers.chat.actor_enqueue import enqueue_web_chat
    from services.message_idempotency_service import MessageIdempotencyService
    from tests.test_message_idempotency_service import _request, _body
    from tests.test_chat_actor_enqueue import _Handler, _metadata
    from unittest.mock import AsyncMock
    from core.exceptions import AppException

    u,cid,i,o,turn=[str(uuid4()) for _ in range(5)]
    with psycopg.connect(single_db) as c:
        c.execute("INSERT INTO users(id,credits) VALUES (%s,1)",(u,))
        c.execute("INSERT INTO conversations(id,user_id) VALUES(%s,%s)",(cid,u))
    db=LocalDBClient(single_db)
    try:
        service=MessageIdempotencyService(db,u,None)
        body=_body(generation_type='chat',client_task_id='client',assistant_message_id=o)
        object.__setattr__(body,'single_file_ref','fref1_test')
        claim=service.claim(_request(),cid,body)
        with psycopg.connect(single_db) as c:
            c.execute("""INSERT INTO messages(id,conversation_id,role,content,status)
                         VALUES(%s,%s,'user','[]','completed'),(%s,%s,'assistant','[]','pending')""",(i,cid,o,cid))
        handler=_Handler()
        handler.org_id=None
        handler.db=db
        meta=_metadata()
        meta.client_task_id='client'
        meta.input_message_id=i
        meta.turn_id=turn
        meta.single_file_grant=dict(request_id=claim.request_id,input_revision=0,resource_id=body.single_file_ref,
              resource_version='a'*64,workspace_owner_id=u,authority_version=1,
              expires_at=(datetime.now(timezone.utc)+timedelta(minutes=3)).isoformat())
        monkeypatch.setattr('services.handlers.chat.actor_enqueue._publish_wakeup',AsyncMock())
        await enqueue_web_chat(handler=handler,external_task_id='client',message_id=o,conversation_id=cid,
                               user_id=u,model_id='model',content=body.content,params={},metadata=meta,
                               task_protocol='model_directed')
        replay=service.claim(_request(),cid,body).replay_response
        assert replay.task_id=='client' and replay.assistant_message.content==[] and replay.user_message is None
        object.__setattr__(body,'single_file_ref','fref1_another')
        with pytest.raises(AppException,match='同一请求'):
            service.claim(_request(),cid,body)
    finally:
        db.close()


def test_reserved_turn_blocks_ordinary_enqueue_and_distinct_request(single_db):
    f = seed(single_db)
    with pytest.raises(psycopg.Error, match='SINGLE_FILE_BINDING_MISSING'), session(f) as c:
        c.execute("SELECT enqueue_generation_turn(%s,%s,%s,'serial','{}')",
                  (Jsonb(dict(f['data'], request_params={})), f['i'], f['turn']))
    with pytest.raises(psycopg.Error, match='SINGLE_FILE_TURN_CLOSED'), session(f) as c:
        c.execute("SELECT claim_message_generation_request(NULL,%s,%s,'other',%s,'other',%s)",
                  (f['u'], f['c'], f['fp'], uuid4()))
    with session(f) as c:
        assert request(c, f)['outcome'] == 'processing'
    submit(f)
    with session(f) as c:
        c.execute('UPDATE users SET status=status WHERE id=%s', (f['u'],))
        assert rpc(c, f, 'read_single_file_grant_v1')['outcome'] == 'active'


def test_revocation_while_waiting_for_authority_rolls_back_admission(single_db):
    from time import monotonic, sleep

    f = seed(single_db, str(uuid4()))
    with ThreadPoolExecutor(1) as pool, session(f) as c:
        c.execute("SELECT user_id FROM org_member_assignments WHERE user_id=%s FOR UPDATE", (f['u'],))
        future = pool.submit(submit, f)
        deadline = monotonic() + 4
        while not c.execute('SELECT EXISTS(SELECT FROM pg_stat_activity WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))').fetchone()[0]:
            assert monotonic() < deadline
            sleep(.01)
            c.execute("SELECT pg_stat_clear_snapshot()")
        c.execute('UPDATE org_member_assignments SET perm_version=2 WHERE user_id=%s', (f['u'],))
        c.commit()
        with pytest.raises(psycopg.Error, match='SINGLE_FILE_AUTHORITY_UNAVAILABLE'):
            future.result(timeout=4)
        assert c.execute('SELECT count(*) FROM tasks WHERE id=%s', (f['t'],)).fetchone()[0] == 0
        assert c.execute('SELECT count(*) FROM single_file_turn_grants WHERE task_id=%s', (f['t'],)).fetchone()[0] == 0


def test_crashed_lease_fails_closed_without_second_claim(single_db):
    f = seed(single_db)
    submit(f)
    with session(f) as c:
        def claim():
            return c.execute('SELECT claim_next_single_file_turn_v1(%s)', (f['c'],)).fetchone()[0]['outcome']
        assert claim() == 'claimed'
        assert claim() == 'busy'
        c.execute("UPDATE tasks SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (f['t'],))
        assert claim() == 'unavailable'
        assert claim() == 'empty'
        assert c.execute('SELECT status,execution_attempt FROM tasks WHERE id=%s', (f['t'],)).fetchone() == ('failed', 1)
        assert c.execute('SELECT active_serial_task_id FROM conversations WHERE id=%s', (f['c'],)).fetchone() == (None,)
        assert c.execute('SELECT status,is_error FROM messages WHERE id=%s', (f['o'],)).fetchone() == ('failed', True)


def test_explicit_revoke_stops_unclaimed_task_immediately(single_db):
    f = seed(single_db)
    submit(f)
    with session(f) as c:
        for _ in range(2):
            assert rpc(c, f, 'revoke_single_file_grant_v1')['outcome'] == 'revoked'
        assert c.execute('SELECT status,execution_attempt FROM tasks WHERE id=%s', (f['t'],)).fetchone() == ('failed', 0)
        assert c.execute('SELECT status,is_error FROM messages WHERE id=%s', (f['o'],)).fetchone() == ('failed', True)
        assert c.execute('SELECT claim_next_single_file_turn_v1(%s)', (f['c'],)).fetchone()[0]['outcome'] == 'empty'


def test_read_running_requires_current_token_and_lease(single_db):
    f = seed(single_db)
    submit(f)
    read = 'read_running_single_file_grant_v1'
    with session(f) as c:
        assert rpc(c, f, read, uuid4()) == {'outcome': 'unavailable'}
        token = c.execute('SELECT claim_next_single_file_turn_v1(%s)', (f['c'],)).fetchone()[0]['execution_token']
        assert rpc(c, f, read, token) == rpc(c, f, 'read_single_file_grant_v1')
        assert rpc(c, f, read, uuid4()) == {'outcome': 'unavailable'}
        c.execute("UPDATE tasks SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (f['t'],))
        assert rpc(c, f, read, token) == {'outcome': 'unavailable'}
        c.execute("UPDATE tasks SET lease_expires_at=now()+interval '1 minute',status='completed' WHERE id=%s", (f['t'],))
        assert rpc(c, f, read, token) == {'outcome': 'unavailable'}
        assert rpc(c, f, 'read_single_file_grant_v1')['outcome'] == 'active'
