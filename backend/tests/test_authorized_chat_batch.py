"""Actor approval from a scoped send, exercised against a disposable PostgreSQL."""
from hashlib import sha256
import json
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest
from core.local_db import LocalDBClient
from services.handlers.chat_image_request import ChatImageNotAcceptedError, freeze_image_request
from services.task_execution import batch_admission, chat_grant, image_batch
from services.task_execution.contracts import TaskError
from services.task_execution.reducer import digest
from services.task_execution.user_changes import UserChange
from services.task_execution.user_control import scope_database
from tests.test_batch_admission import batch_schema, facts, isolated_db


@pytest.mark.parametrize('patch', [
    {'max_images':True}, {'max_credits':0}, {'max_credits':301}, {'max_images':16},
    {'items':[2,2]}, {'items':[1]}, {'items':[True,3]}, {'items':[4,101]}, {'approved':True},
])
def test_strict_grant(patch):
    grant = dict(source_message_id=str(uuid4()), items=[2,4], max_images=2, max_credits=60)
    with pytest.raises(ValueError):
        chat_grant.ImageGrant.model_validate({**grant, **patch})


@pytest.mark.parametrize('mode', ['first','delegated','wrong','over','superseded',
                                  'expired','changed','revoked','replay','none','plan','copied','version','material','swap','override'])
async def test_single_send_to_real_acceptance(batch_schema, facts, mode, monkeypatch):
    parent = facts['parent']
    origin = facts['snapshot']['origin']
    user, conv, token = facts['user'], origin['conversation_id'], facts['token']
    client = LocalDBClient(psycopg.conninfo.make_conninfo(facts['dsn'], user='everydayai'))
    scoped = scope_database(client, user, None)
    handler = Obj(db=client, _actor_enabled=True, org_id=None, _actor_execution_token=token)
    request = Obj(user_id=user, conversation_id=conv, task_id=parent,
                  permission_mode='plan' if mode=='plan' else 'auto')
    message = '只生成第二和第四项'
    mid = origin['input_message_id']
    eid = str(uuid4())
    event = UserChange(event_id=eid,owner_task_id=parent,delivered=True,message=message,
                       message_sha256=sha256(message.encode()).hexdigest())
    target = dict(artifact_id='a',object_key='saved',revision=3,sha256='a'*64,pending=[2,4],compiled={'2':'ok','4':'ok'})
    monkeypatch.setattr(chat_grant, '_target', lambda state: target)
    frozen_target = {**target}
    if mode=='version':
        frozen_target['revision']=2
    if mode=='material':
        frozen_target['sha256']='b'*64
    if mode=='swap':
        frozen_target['artifact_id']='other'
    from services.handlers.chat import actor_enqueue
    from tests.test_chat_actor_enqueue import _Handler, _metadata
    from schemas.message import TextPart
    sender, metadata = _Handler(), _metadata()
    metadata.input_message_id = mid
    metadata.image_target = frozen_target
    metadata.image_grant = chat_grant.ImageGrant(source_message_id=str(uuid4()), max_images=2,
        max_credits=1 if mode=='over' else 100, items=[] if mode=='delegated' else [2,3] if mode=='wrong' else [2,4])
    monkeypatch.setattr(actor_enqueue, '_stable_task_id', lambda **kwargs: parent)
    monkeypatch.setattr(actor_enqueue, '_publish_wakeup', AsyncMock())
    await actor_enqueue.enqueue_web_chat(handler=sender, external_task_id='client', message_id=str(uuid4()),
        conversation_id=conv,user_id=user,model_id='auto',content=[TextPart(text=message)],
        params=dict(operation='send',permission_mode='auto'),metadata=metadata,task_protocol='model_directed')
    context = sender.db.calls[0][1]['p_delivery_context'].obj
    raw = context.pop('image_grant')
    if mode=='expired':
        raw['expires']=1
    if mode=='copied':
        raw['task_id']=str(uuid4())
    if mode=='changed':
        raw['message_sha256']='0'*64
    proof = dict(event_id=eid,owner_task_id=parent,message_sha256=event.message_sha256,
                 artifact_id='a',object_key='saved',revision=3,tool='generate_image',proposed_items=[2,4])
    slots = {}
    checkpoint = {'_media_decisions_v1':dict(items=[proof],bindings=slots)}
    if mode=='superseded':
        context['image_grant']=raw
    elif mode!='none':
        context['image_grant']=raw
        checkpoint.update(_task_followup_input_checkpoint={},_task_followup=dict(
            input_sha256=event.message_sha256,input_message_id=mid))
    runtime = Obj(task_id=parent,task_user_changes=Obj(items=[event]),checkpoint_base=checkpoint,
                  task_execution_state=Obj(artifacts=[]))
    ops=Obj(runtime=runtime,bindings={})
    owner=Obj(task_id=parent,conversation_id=conv,user_id=user,org_id=None,image_execution_token=token,
              cancellation_event=None,_task_image_operations=ops)
    calls=[]
    args=dict(mode='text_to_image',prompt='exact')
    for index in (2,4):
        key=f'call-{index}'
        slots[key]=dict(artifact_id='a',object_key='saved',revision=3,item_index=index,compiled_arguments_sha256='other' if mode=='override' else 'ok',tool='generate_image')
        calls.append(dict(name='generate_image',id=key))
        ops.bindings[key]=Obj(planning_artifact_id=key,arguments_sha256=digest(args))
        recipe=dict(normalized=args,resolved=[],arguments_sha256=digest(args))
        runtime.task_execution_state.artifacts.append(Obj(id=key,inline_text=json.dumps(recipe)))
    review=AsyncMock(return_value=False)
    monkeypatch.setattr(image_batch,'request_confirmation',review)
    monkeypatch.setattr(image_batch,'input_guard',lambda _:lambda: None)
    async def run():
        await image_batch.confirm(handler,request,runtime,calls,ops,set(ops.bindings),None)
    def submit(key):
        frozen=freeze_image_request(args,[],origin={**origin,'tool_call_id':key},max_requests=6,max_credits=100)
        return batch_admission.accept_reviewed(scoped,owner,frozen,args)['outcome']
    try:
        with psycopg.connect(facts['dsn'],autocommit=True) as db:
            db.execute('UPDATE tasks SET delivery_context=%s WHERE id=%s',(Jsonb(context),parent))
            if mode not in ('none','superseded'):
                with pytest.raises(ChatImageNotAcceptedError):
                    chat_grant.guard_unbound(owner,dict(delivery_context=context),'freeform')
            expected=0
            if mode in ('first','delegated','revoked','replay'):
                await run()
                review.assert_not_awaited()
                if mode=='revoked':
                    db.execute("UPDATE tasks SET delivery_context=delivery_context-'image_grant' WHERE id=%s",(parent,))
                    with pytest.raises(ChatImageNotAcceptedError):
                        submit('call-2')
                else:
                    for key in ops.bindings:
                        chat_grant.guard_unbound(owner,dict(delivery_context=context),key)
                        assert submit(key)=='accepted'
                        assert submit(key)=='replay'
                    expected=2
                    if mode=='replay':
                        proof['proposed_items']=proof.pop('approved_items')
                        with pytest.raises(TaskError,match='IMAGE_GRANT_USED'):
                            await run()
            else:
                with pytest.raises(TaskError):
                    await run()
                assert review.await_count==int(mode in ('none','superseded'))
                assert 'approved_items' not in proof
            assert db.execute("SELECT count(*) FROM tasks WHERE type='image' AND conversation_id=%s",
                              (conv,)).fetchone()[0]==expected
    finally:
        client.close()


@pytest.mark.asyncio
async def test_skill_snapshot_postgres(batch_schema, facts, monkeypatch):
    from psycopg.rows import dict_row
    from tests.test_reference_prompts_v7 import prepare_drafts
    from services.task_execution import item_confirmation, content_objects as co

    state = await prepare_drafts(monkeypatch, False, 6)
    user = facts['user']
    conv = facts['snapshot']['origin']['conversation_id']
    source = str(uuid4())
    grant = chat_grant.ImageGrant(source_message_id=source, items=[2,4], max_images=2, max_credits=100)
    with psycopg.connect(facts['dsn'], row_factory=dict_row) as db:
        cur = db.cursor()
        cur.execute('''CREATE TEMP TABLE agent_task_states (owner_task_id uuid, conversation_id uuid,
                    actor_user_id uuid, org_id uuid, state jsonb)''')
        cur.execute("INSERT INTO messages(id,conversation_id,role,status,content) VALUES (%s,%s,'assistant','completed','[]')",
                    (source, conv))
        cur.execute("UPDATE tasks SET assistant_message_id=%s,status='completed' WHERE id=%s", (source, facts['parent']))
        cur.execute("INSERT INTO agent_task_states VALUES (%s,%s,%s,NULL,%s)",
                    (facts['parent'],conv,user,Jsonb(state.model_dump(mode='json'))))
        def capture():
            return chat_grant.snapshot(cur,grant,user_id=user,org_id=None,conversation_id=conv)
        target = capture()
        assert target['pending'] == list(range(1,7))
        ledger = {}
        runtime = Obj(checkpoint_base={'_media_decisions_v1':ledger})
        for i in grant.items:
            ref = dict(artifact_id=target['artifact_id'],item_index=i)
            native, _ = co.compile_input(state,'generate_image',{},ref)
            item_confirmation.record_slot(runtime,state,dict(id=str(i),name='generate_image'),ref,compiled=native)
            assert ledger['bindings'][str(i)]['compiled_arguments_sha256']==target['compiled'][str(i)]
        cur.execute("INSERT INTO messages(id,conversation_id,role,status,content,created_at) VALUES (%s,%s,'assistant','completed','[]',NOW()+interval '1 second')",
                    (str(uuid4()), conv))
        with pytest.raises(ValueError,match='IMAGE_GRANT_TARGET_CHANGED'):
            capture()
        db.rollback()
