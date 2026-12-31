"""Real runtime-role RLS in an isolated loopback cluster, no app credentials."""
from pathlib import Path
from uuid import uuid4
import json
import pytest
import psycopg
from pydantic import ValidationError
from tests.test_knowledge_workspace_v2 import local_db, command, document
from services.knowledge_workspace.chat import KnowledgeRun, roots
from core.exceptions import AppException
from schemas.message import GenerateRequest
from services.message_idempotency_service import MessageIdempotencyService

@pytest.fixture(scope='module')
def v3_db(local_db):
    make,actors=local_db
    with psycopg.connect(**make.admin_args) as c:
        c.execute('SET LOCAL ROLE everydayai')
        c.execute("ALTER TABLE messages ADD COLUMN conversation_id uuid, ADD COLUMN role text DEFAULT 'user', ADD COLUMN actor_id uuid, ADD COLUMN org_id uuid")
        c.execute("GRANT SELECT ON messages TO everydayai_runtime; ALTER TABLE messages ENABLE ROW LEVEL SECURITY; CREATE POLICY test_message_scope ON messages USING(actor_id=NULLIF(current_setting('app.actor_user_id',true),'')::uuid AND org_id IS NOT DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid)")
        c.execute('RESET ROLE')
        c.execute((Path(__file__).resolve().parents[1]/'migrations/305_knowledge_chat_v3.sql').read_text())
        c.execute((Path(__file__).resolve().parents[1]/'migrations/306_knowledge_chat_application_role.sql').read_text())
    return make,actors

def start(make,repo,refs,input_id=None,conversation_id=None):
    input_id=input_id or str(uuid4());conversation_id=conversation_id or str(uuid4())
    with psycopg.connect(**make.admin_args) as c:
        c.execute('INSERT INTO conversations(id) VALUES(%s) ON CONFLICT DO NOTHING',(conversation_id,))
        c.execute("INSERT INTO messages(id,conversation_id,role,knowledge_refs,actor_id,org_id) VALUES(%s,%s,'user',%s,%s,%s) ON CONFLICT DO NOTHING",(input_id,conversation_id,json.dumps(refs),repo.scope.actor_user_id,repo.scope.org_id))
    return KnowledgeRun.start(repo,conversation_id=conversation_id,input_message_id=input_id),input_id,conversation_id

def ref(obj):return {'root':{'kind':'container','id':str(obj['container_id'])},'policy':'latest_saved'}

def test_strict_protocol_fingerprint():
    root={'root':{'kind':'object','id':str(uuid4())},'policy':'latest_saved'}
    kwargs={'content':[{'type':'text','text':'使用售后资料'}],'knowledge_refs':[root,root]}
    body=GenerateRequest(**kwargs);assert len(body.knowledge_refs)==1
    original=MessageIdempotencyService.build_fingerprint('c',body)
    other={'root':{'kind':'container','id':str(uuid4())},'policy':'latest_saved'}
    assert original!=MessageIdempotencyService.build_fingerprint('c',GenerateRequest(**{**kwargs,'knowledge_refs':[other]}))
    for reserved in ('actor','org','snapshot_id','authorized'):
        with pytest.raises(ValidationError):GenerateRequest(**{**kwargs,'knowledge_refs':[{**root,reserved:True}]})
    with pytest.raises(ValidationError):GenerateRequest(**{**kwargs,'knowledge_refs':[root]*9})

def test_snapshot_replay_new_turn_and_scope(v3_db):
    make,_=v3_db;r=make();obj=document(r);reference=ref(obj)
    run,mid,cid=start(make,r,[reference]);root=run.introduction()['roots'][0]['handle']
    outline=run.execute('outline',{'root_handle':root});handle=next(x['handle'] for x in outline['items'] if x['source']['url'].startswith('/knowledge?object='+str(obj['id'])))
    assert '验收关键词' in run.execute('read',{'root_handle':root,'item_handles':[handle]})['items'][0]['body']
    r.command(command('save_document',{'object_id':obj['id'],'expected_revision':2,'body':'新一轮资料'}))
    replay=KnowledgeRun.start(r,conversation_id=cid,input_message_id=mid);assert replay.id==run.id
    assert '验收关键词' in replay.execute('read',{'root_handle':root,'item_handles':[handle]})['items'][0]['body']
    fresh,_,_=start(make,r,[reference]);newroot=fresh.introduction()['roots'][0]['handle']
    assert fresh.execute('search',{'root_handle':newroot,'query':'新一轮资料'})['items'][0]['source']['revision']==3
    with pytest.raises(AppException):fresh.execute('read',{'root_handle':newroot,'item_handles':[handle]})
    assert all(str(x['id'])!=str(obj['container_id']) for x in roots(make(1))['items'])
    with pytest.raises(AppException):start(make,make(1),[reference])
    with pytest.raises(AppException):start(make,make(0,1),[reference])

def test_revoke(v3_db):
    make,actors=v3_db;owner=make();obj=document(owner)
    owner.command(command('set_member',{'container_id':obj['container_id'],'user_id':actors[1],'role':'viewer','status':'active'}))
    run,_,_=start(make,make(1),[ref(obj)]);root=run.introduction()['roots'][0]['handle']
    handle=run.execute('outline',{'root_handle':root})['items'][0]['handle']
    run.execute('read',{'root_handle':root,'item_handles':[handle]})
    owner.command(command('set_member',{'container_id':obj['container_id'],'user_id':actors[1],'role':'viewer','status':'removed'}))
    with pytest.raises(AppException):run.execute('outline',{'root_handle':root})
    with pytest.raises(AppException):run.execute('read',{'root_handle':root,'item_handles':[handle]})
    with pytest.raises(AppException):run.revalidate()

def test_pagination_partial_read_and_cursor_tampering(v3_db):
    make,_=v3_db;r=make();obj=document(r)
    r.command(command('save_document',{'object_id':obj['id'],'expected_revision':2,'body':'规则数据'*7000}))
    run,_,_=start(make,r,[ref(obj)]);root=run.introduction()['roots'][0]['handle'];h=run.execute('outline',{'root_handle':root,'limit':1})['items'][0]['handle']
    one=run.execute('read',{'root_handle':root,'item_handles':[h]})['items'][0]
    assert one['status']=='partial' and one['next_cursor'] and len(one['body'])==8000
    two=run.execute('read',{'root_handle':root,'item_handles':[h],'cursor':one['next_cursor']})['items'][0];assert len(two['body'])==8000
    with pytest.raises(AppException):run.execute('outline',{'root_handle':root,'cursor':one['next_cursor']})
    with pytest.raises(AppException):run.execute('read',{'root_handle':root,'item_handles':[h],'cursor':one['next_cursor']+'x'})
    with r.cursor() as c:
        c.execute('SELECT state FROM kb_read_receipts WHERE snapshot_id=%s',(run.id,));assert 'body_complete' not in {row['state'] for row in c.fetchall()}

def test_child_not_a_root(v3_db):
    make,_=v3_db;r=make();obj=document(r)
    child=r.command(command('create_object',{'container_id':obj['container_id'],'parent_id':obj['id'],'kind':'document','title':'子资料','body':'不能作为总分支','position':{'x':0,'y':0}}))['object_id']
    with pytest.raises(AppException):start(make,r,[{'root':{'kind':'object','id':str(child)},'policy':'latest_saved'}])

from tests.test_knowledge_files import file_client, uploaded

def test_file_versions_fixed_reference_materialize_and_removal(v3_db,file_client,monkeypatch):
    from services.knowledge_workspace import materialize as staging
    client,ctx,settings,r,make=file_client
    monkeypatch.setattr(staging,'get_settings',lambda:settings)
    source=document(r);oid=source['id'];bid=uploaded(client,oid,'固定资料第一版')['binding_id']
    run,_,_=start(make,r,[ref(source)]);root=run.introduction()['roots'][0]['handle']
    fh=next(i['handle'] for i in run.snapshot['items'] if i['type']=='file')
    uploaded(client,oid,'新资料第二版',binding_id=bid,expected_revision='1')
    value=run.execute('read',{'root_handle':root,'item_handles':[fh],'materialize':True})['items'][0]
    assert value['body']=='固定资料第一版'
    from services.file_executor import FileExecutor
    fs=FileExecutor(settings.file_workspace_root,ctx.user_id,ctx.org_id)
    assert fs.resolve_safe_path(value['workspace_path']).read_text()=='固定资料第一版'
    assert run.materialized_assets()[0].asset_id.startswith('knowledge:')
    assert value['canonical_asset_id']!=value['attachment_ref_id']
    staging.cleanup(run)
    assert not fs.resolve_safe_path(value['workspace_path']).exists()
    assert run.materialized_assets() and fs.resolve_safe_path(value['workspace_path']).exists()
    target=document(r);tid=target['id']
    result=client.post(f'/api/knowledge/objects/{tid}/files/reference',json={'command_id':str(uuid4()),'source_object_id':str(oid),'source_binding_id':bid,'source_revision':1})
    assert result.status_code==200
    fixed,_,_=start(make,r,[ref(target)]);fr=fixed.snapshot['roots'][0]['handle'];fixed_h=next(i['handle'] for i in fixed.snapshot['items'] if i['type']=='file')
    removed=client.request('DELETE',f'/api/knowledge/objects/{oid}/files/{bid}',json={'command_id':str(uuid4()),'expected_revision':2});assert removed.status_code==200
    with pytest.raises(AppException):run.materialized_assets()
    assert fixed.execute('read',{'root_handle':fr,'item_handles':[fixed_h]})['items'][0]['body']=='固定资料第一版'


def test_reference_scope_rules_and_real_tool_handler(v3_db):
    make,_=v3_db;r=make();source=document(r)
    target_id=r.command(command('create_object',{'container_id':source['container_id'],'kind':'topic','title':'另一总分支','body':'被引用资料','position':{'x':0,'y':0}}))['object_id']
    target=r.object(target_id)
    rule=r.command(command('create_object',{'container_id':source['container_id'],'parent_id':source['id'],'kind':'rule','title':'退货规则','body':'仅支持签收后七天内退货','position':{'x':0,'y':0}}))['object_id']
    r.command(command('connect',{'source_object_id':source['id'],'target_object_id':target['id'],'relation_type':'reference'}))
    run,_,_=start(make,r,[{'root':{'kind':'object','id':str(source['id'])},'policy':'latest_saved'}]);root=run.snapshot['roots'][0]['handle']
    first=run.execute('outline',{'root_handle':root})
    source_h=next(i['handle'] for i in run.snapshot['items'] if i['id']==str(source['id']) and i['type']=='object')
    link=next(l for l in run.snapshot['links'] if l['source_object_id']==str(source['id']))
    followed=run.execute('follow_reference',{'root_handle':root,'link_handle':link['handle']})
    assert followed['item_handle'] and 'knowledge?' in followed['source']['url']
    assert len([i for i in run.snapshot['items'] if i['id']==str(target['id'])])==1
    result=run.execute('read',{'root_handle':root,'item_handles':[source_h]})
    assert result['items'][0]['rules'][0]['body']=='仅支持签收后七天内退货'
    assert not result['coverage']['full_framework_ready']
    with pytest.raises(AppException):run.execute('follow_reference',{'root_handle':root,'link_handle':str(uuid4())})


@pytest.mark.asyncio
async def test_reference_source_receipt_public_refusal(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.agent.tool_executor import ToolExecutor

    cursor = Mock()
    cursor.fetchone.return_value = None
    source = dict(type='object', id='a', root_handle='r', handle='private-source')
    link = dict(handle='private-link', root_handle='r', source_object_id='a', target_object_id='x')
    run = KnowledgeRun(SimpleNamespace(cursor=lambda: nullcontext(cursor)), 'snap',
                       dict(roots=[{'handle':'r'}], items=[source], refs=[], links=[link]))
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: None)
    authorize = Mock()
    monkeypatch.setattr(run, '_authorize', authorize)
    executor = SimpleNamespace(knowledge_run=run, personal_context_allowed=True)
    args = dict(root_handle='r', link_handle='private-link')
    handle = ToolExecutor._knowledge_handler(executor, 'follow_reference')
    result = await handle(args)
    authorize.assert_called_once_with(cursor, source)
    assert cursor.execute.call_args.args[1] == ('snap', 'private-source')
    assert result.status == 'error' and result.metadata == {'retryable': False}
    assert result.summary == result.error_message and '来源回执' in result.summary
    assert 'private' not in str(result) and not getattr(run, 'knowledge_used', False)

    from services.knowledge_workspace.chat import MissingReferenceSourceReceipt
    code = 'KNOWLEDGE_READ_REFERENCE_SOURCE_FIRST'
    for action, error in (
        ('follow_reference', AppException(code, 'private')),
        ('follow_reference', MissingReferenceSourceReceipt('OTHER', 'private')),
        ('read', MissingReferenceSourceReceipt(code, 'private')),
    ):
        authorize.side_effect = error
        with pytest.raises(AppException) as caught:
            if action == 'read':
                monkeypatch.setattr(run, 'execute', Mock(side_effect=error))
                await ToolExecutor._knowledge_handler(executor, action)(args)
            else:
                await handle(args)
        assert caught.value is error


@pytest.mark.asyncio
async def test_reference_blank_handle_public_refusal(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.agent.tool_executor import ToolExecutor

    run = KnowledgeRun(SimpleNamespace(cursor=lambda: nullcontext(Mock())), 'snap',
                       dict(roots=[{'handle':'r'}], items=[], refs=[], links=[{'handle':'ok','root_handle':'r'}]))
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: None)
    executor = SimpleNamespace(knowledge_run=run, personal_context_allowed=True)
    handle = ToolExecutor._knowledge_handler(executor, 'follow_reference')
    for key in ('', '  ', '\t'):
        result = await handle(dict(root_handle='r', link_handle=key))
        assert result.status == 'error' and result.metadata == {'retryable': False}
        assert result.summary == result.error_message and 'links' in result.summary
        assert not getattr(run, 'knowledge_used', False)
    for args in ({'root_handle':'r'}, {'root_handle':'r','link_handle':' ok '},
                 {'root_handle':'other','link_handle':''}):
        with pytest.raises(AppException) as error:
            await handle(args)
        assert error.value.code == 'KNOWLEDGE_NOT_FOUND'
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: {'stop_reason': 'budget_exhausted'})
    assert run.execute('follow_reference', {'root_handle':'r','link_handle':''}) == {'stop_reason':'budget_exhausted'}

    from services.knowledge_workspace.chat import BlankReferenceHandle
    code = 'KNOWLEDGE_BLANK_REFERENCE_HANDLE'
    for action, args, error in (
        ('follow_reference', {'link_handle':''}, AppException(code, 'private')),
        ('follow_reference', {'link_handle':''}, BlankReferenceHandle('OTHER', 'private')),
        ('follow_reference', {}, BlankReferenceHandle(code, 'private')),
        ('follow_reference', {'link_handle':'x'}, BlankReferenceHandle(code, 'private')),
        ('read', {'link_handle':''}, BlankReferenceHandle(code, 'private')),
    ):
        monkeypatch.setattr(run, 'execute', Mock(side_effect=error))
        with pytest.raises(AppException) as raised:
            await ToolExecutor._knowledge_handler(executor, action)(args)
        assert raised.value is error


def test_reference_hop_provenance_and_rollback(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    receipts = [('A', 'outline_seen')]
    visible = {'a', 'b', 'c'}
    class Cursor:
        def execute(self, sql, params):
            if sql.startswith('SELECT id FROM public.kb_objects'):
                self.row = {'id':params[0]} if params[0] in visible else None
            elif sql.startswith('SELECT 1 FROM public.kb_read_receipts'):
                assert params[0] == 'snap'
                self.row = next(({'exists':1} for handle, state in receipts
                                 if handle == params[1] and ('reference_followed' not in sql
                                                             or state == 'reference_followed')), None)
            elif sql.startswith('INSERT INTO public.kb_read_receipts'):
                receipts.append((params[1], params[2]))
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.row

    @contextmanager
    def cursor():
        count = len(receipts)
        try:
            yield Cursor()
        except Exception:
            del receipts[count:]
            raise

    items = [dict(id=i, handle=i.upper(), title='同名', type='object', revision=1, root_handle='r',
                  reference_only=i!='a') for i in 'abc']
    links = [dict(handle=a+b, source_object_id=a, target_object_id=b, relation_type='reference',
                  root_handle='r') for a,b in ('ab','ba','ac','ad')]
    run = KnowledgeRun(SimpleNamespace(cursor=cursor), 'snap',
                       dict(roots=[{'handle':'r'},{'handle':'other'}], refs=[], items=items, links=links))
    monkeypatch.setattr(run, '_retrieval_charge', lambda *args: None)

    def follow(link, root='r'):
        return run.execute('follow_reference', dict(root_handle=root, link_handle=link))

    for link, root in [('ab','other'), ('missing','r'), ('ad','r')]:
        with pytest.raises(AppException):
            follow(link,root)
    assert receipts == [('A','outline_seen')]
    first = follow('ab')
    assert (first['snapshot_id'], first['root_handle'], first['link_handle']) == ('snap','r','ab')
    assert (first['source_handle'], first['relation_type'], first['item_handle']) == ('A','reference','B')
    assert not first['target_previously_followed'] and 'object=b' in first['source']['url']
    assert receipts == [('A','outline_seen'), ('B','reference_followed')]
    assert not follow('ba')['target_previously_followed']  # A had only been listed.
    assert follow('ab')['target_previously_followed']
    previous = receipts.copy()
    for denied in ('c','a'):
        visible.remove(denied)
        with pytest.raises(AppException) as error:
            follow('ac')
        assert error.value.code == 'KNOWLEDGE_NOT_FOUND' and receipts == previous
        visible.add(denied)
    monkeypatch.setattr(run, '_retrieval_charge', lambda *args: {'stop_reason':'budget_exhausted'})
    assert follow('ac') == {'stop_reason':'budget_exhausted'} and receipts == previous


@pytest.mark.asyncio
async def test_tool_runtime_handler_and_catalog_scope(v3_db):
    from types import SimpleNamespace
    from services.agent.tool_executor import ToolExecutor
    from services.tools.catalog import build_tool_catalog
    from services.tools.runtime_context import executor_context
    from services.tools.policy import ToolPolicy
    from services.tools.legacy import LegacyAdvertisement
    make,actors=v3_db;r=make();obj=document(r);run,_,_=start(make,r,[ref(obj)])
    executor=ToolExecutor(SimpleNamespace(pool=r.pool),actors[0],str(uuid4()),org_id=r.scope.org_id,knowledge_run=run,tool_entrypoint='model')
    context=executor_context(executor);registry=build_tool_catalog();policy=ToolPolicy(registry)
    advertised=registry.resolve(context,policy=policy,advertisement=LegacyAdvertisement()).advertised
    assert 'knowledge_read' in advertised
    executor.knowledge_run=None
    denied=registry.resolve(executor_context(executor),policy=policy,advertisement=LegacyAdvertisement()).allowed
    assert 'knowledge_read' not in denied
    executor.knowledge_run=run
    result=await executor._knowledge_handler('outline')({'root_handle':run.snapshot['roots'][0]['handle']})
    assert json.loads(result.summary)['items']


def test_message_binding_cannot_be_taken_from_another_actor(v3_db):
    make,_=v3_db;r=make();obj=document(r)
    run,mid,cid=start(make,r,[ref(obj)])
    with pytest.raises(AppException):KnowledgeRun.start(make(1),conversation_id=cid,input_message_id=mid)
    with pytest.raises(AppException):KnowledgeRun.start(r,conversation_id=str(uuid4()),input_message_id=mid)
    with make(1).cursor() as c:
        c.execute('SELECT id FROM kb_read_snapshots WHERE id=%s',(run.id,));assert c.fetchone() is None


def test_actual_source_footer_and_no_false_full_read(v3_db):
    make,_=v3_db;r=make();obj=document(r)
    run,_,_=start(make,r,[ref(obj)]);root=run.snapshot['roots'][0]['handle']
    assert '尚未读取' in run.evidence_footer()
    h=run.execute('outline',{'root_handle':root})['items'][0]['handle']
    assert '尚未读取' in run.evidence_footer()
    read=run.execute('read',{'root_handle':root,'item_handles':[h]})
    footer=run.evidence_footer();assert read['items'][0]['source']['url'] in footer
    assert '本次实际读取' in footer and '版本 2' in footer


@pytest.mark.parametrize('args',[{'root_handle':{}},{'root_handle':'x','actor':'forged'},{'root_handle':'x','materialize':'false'},{'root_handle':'x','item_handles':'bad'}])
def test_model_cannot_inject_authority_or_coerce_arguments(v3_db,args):
    make,_=v3_db;r=make();obj=document(r);run,_,_=start(make,r,[ref(obj)])
    with pytest.raises(AppException):run.execute('read',args)


@pytest.mark.asyncio
async def test_plain_chat_does_not_acquire_knowledge_scope():
    from types import SimpleNamespace
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    handler=SimpleNamespace(org_id=None)
    await prepare_knowledge_run(handler,object(),'legacy-user','legacy-conversation')
    assert handler._knowledge_run is None
    with pytest.raises(AppException):
        await prepare_knowledge_run(handler,object(),'legacy-user','legacy-conversation',required=True)


@pytest.mark.asyncio
async def test_plain_model_answer_and_evidence_survive_finalization(v3_db,monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from tests.test_chat_execution_engine import _request
    from services.handlers.chat.execution_engine import execute_chat
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.tools.runtime_context import catalog_context
    from services.conversation_turn_runtime import ConversationTurnRuntime
    make,_=v3_db;r=make();obj=document(r);run,_,_=start(make,r,[ref(obj)])
    root=run.snapshot['roots'][0]['handle'];h=run.execute('outline',{'root_handle':root})['items'][0]['handle']
    source=run.execute('read',{'root_handle':root,'item_handles':[h]})['items'][0]['source']['url']
    async def stream(**kwargs):
        yield SimpleNamespace(content='中文正文中的',thinking_content=None,tool_calls=None,prompt_tokens=3,completion_tokens=0,credits_consumed=None,finish_reason=None)
        assert sink.text=='中文正文中的'  # Actual native read, before model completion.
        yield SimpleNamespace(content='验收关键词',thinking_content=None,tool_calls=None,prompt_tokens=0,completion_tokens=2,credits_consumed=None,finish_reason='stop')
    prepared=SimpleNamespace(execution_context=catalog_context('org-1'),adapter=SimpleNamespace(stream_chat=stream,close=AsyncMock()),
        permission=SimpleNamespace(mode=SimpleNamespace(value='auto'),need_exit_attachment=False,get_reminder=lambda _:''),
        core_tools=[],stream_kwargs={},tool_context=SimpleNamespace(discovered_tools=set(),build_context_prompt=lambda:''),messages=[],
        budget=SimpleNamespace(stop_reason=None,turns_used=0))
    prepared.budget.use_turn=lambda:setattr(prepared.budget,'turns_used',prepared.budget.turns_used+1)
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_chat_stream',AsyncMock(return_value=prepared))
    # Cleanup settings are separate from the real database fixture.
    monkeypatch.setattr('services.knowledge_workspace.materialize.cleanup',lambda value:None)
    audited=[]
    async def audit(candidate,facts,*args,**kwargs):
        assert candidate==['中文正文中的验收关键词']
        assert any('中文正文中的验收关键词' in fact['text'] for fact in facts)
        audited.append(candidate)
    monkeypatch.setattr('services.knowledge_workspace.grounding.audit',audit)
    handler=SimpleNamespace(org_id='org-1',_adapter=None,_knowledge_run=run,_calculate_credits=lambda u:u['completion_tokens'])
    sink=CollectingExecutionSink();sink.flush=AsyncMock(side_effect=lambda:None)
    runtime=ConversationTurnRuntime(conversation_id='conv-1',task_id='task-1',turn_id='turn-1',cancellation_event=asyncio.Event())
    result=await execute_chat(handler=handler,request=_request(),runtime=runtime,sink=sink)
    assert [part.text for part in result.parts if part.type == 'text'][0]=='中文正文中的验收关键词'
    assert result.parts[0].type == 'text'
    assert not any(getattr(part,'tool_name',None)=='knowledge_answer_verification' for part in result.parts)
    assert audited==[]
    assert source in result.parts[-1].text
    assert source in sink.text+json.dumps(sink.blocks,ensure_ascii=False)
    sink.flush.assert_awaited_once()


def test_followed_target_inherits_only_its_explicit_rules(v3_db):
    make,_=v3_db;r=make();source=document(r);cid=source['container_id']
    def create(kind,title,parent=None):
        payload={'container_id':cid,'kind':kind,'title':title,'body':title,'position':{'x':0,'y':0}}
        if parent:payload['parent_id']=parent
        return str(r.command(command('create_object',payload))['object_id'])
    target=create('topic','引用目标')
    rule=create('rule','目标专用规则',target)
    unrelated=create('document','不得越界的兄弟资料',target)
    global_rule=create('rule','空间通用规则')
    r.command(command('connect',{'source_object_id':source['id'],'target_object_id':target,'relation_type':'reference'}))
    run,_,_=start(make,r,[{'root':{'kind':'object','id':str(source['id'])},'policy':'latest_saved'}]);root=run.snapshot['roots'][0]['handle']
    assert unrelated not in {i['id'] for i in run.snapshot['items']}
    run.execute('outline',{'root_handle':root})
    sh=next(i['handle'] for i in run.snapshot['items'] if i['id']==str(source['id']))
    own=run.execute('read',{'root_handle':root,'item_handles':[sh]})['items'][0]
    assert {x['body'] for x in own['rules']}=={'空间通用规则'}
    rh=next(i['handle'] for i in run.snapshot['items'] if i['id']==rule)
    with pytest.raises(AppException):run.execute('read',{'root_handle':root,'item_handles':[rh]})
    followed=run.execute('follow_reference',{'root_handle':root,'link_handle':run.snapshot['links'][0]['handle']})
    read=run.execute('read',{'root_handle':root,'item_handles':[followed['item_handle']]})['items'][0]
    assert {x['body'] for x in read['rules']}=={'空间通用规则','目标专用规则'}


@pytest.mark.asyncio
async def test_runtime_uses_persisted_refs_and_reuses_snapshot(v3_db,monkeypatch):
    from types import SimpleNamespace
    from services.handlers.context_snapshot import ContextAnchor
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    make,_=v3_db;r=make();obj=document(r);original,mid,cid=start(make,r,[ref(obj)])
    monkeypatch.setattr('api.routes.knowledge.enabled',lambda ctx:True)
    handler=SimpleNamespace(db=SimpleNamespace(pool=r.pool),org_id=r.scope.org_id,_personal_context_allowed=True)
    anchor=ContextAnchor(task_id=str(uuid4()),conversation_id=cid,turn_id=str(uuid4()),input_message_id=mid,base_revision=0,through_message_id=None,org_id=r.scope.org_id)
    await prepare_knowledge_run(handler,anchor,r.scope.actor_user_id,cid,required=True)
    assert handler._knowledge_run.id==original.id
    handler._personal_context_allowed=False
    with pytest.raises(AppException):await prepare_knowledge_run(handler,anchor,r.scope.actor_user_id,cid,required=True)
    assert handler._knowledge_run is None


@pytest.mark.asyncio
async def test_retry_restores_saved_reference_and_rejects_nonpersonal_context(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock,Mock
    from fastapi import HTTPException
    from schemas.message import GenerationType
    from services.knowledge_workspace.message_intent import prepare_knowledge_intent
    reference={'root':{'kind':'object','id':str(uuid4())},'policy':'latest_saved'}
    body=GenerateRequest(content=[{'type':'text','text':'重试'}],operation='retry',original_message_id=str(uuid4()),params={'_knowledge_refs_required':False,'knowledge_refs':['forged']})
    db=MagicMock();q=db.table.return_value
    q.select.return_value=q;q.eq.return_value=q;q.maybe_single.return_value=q
    q.execute.side_effect=[SimpleNamespace(data={'role':'assistant','reply_to_message_id':'saved'}),SimpleNamespace(data={'knowledge_refs':[reference]}),SimpleNamespace(data={'scope_type':'user','user_id':'actor'})]
    monkeypatch.setattr('api.routes.knowledge.enabled',lambda _:True)
    validator=Mock();monkeypatch.setattr('services.knowledge_workspace.message_intent.validate',validator)
    monkeypatch.setattr('services.knowledge_workspace.message_intent.repository',lambda *args:'scoped-repository')
    await prepare_knowledge_intent(db,body,'actor','org','conversation',GenerationType.CHAT)
    assert body.params=={'_knowledge_refs_required':True}
    validator.assert_called_once_with('scoped-repository',[reference])
    q.execute.side_effect=[SimpleNamespace(data={'role':'user','knowledge_refs':[reference]}),SimpleNamespace(data={'scope_type':'channel','user_id':'actor'})]
    with pytest.raises(HTTPException) as exc:await prepare_knowledge_intent(db,body,'actor','org','conversation',GenerationType.CHAT)
    assert exc.value.status_code==403


@pytest.mark.parametrize('role',['everydayai','everydayai_runtime'])
def test_application_and_runtime_roles_read_with_same_rls(v3_db,file_client,role):
    from psycopg_pool import ConnectionPool
    from services.knowledge_workspace.repository import Repository
    client,ctx,settings,owner,make=file_client
    source=document(owner);uploaded(client,source['id'],'应用连接角色附件验证')
    with ConnectionPool(kwargs={**make.admin_args,'options':'-c role='+role},min_size=1,max_size=2) as pool:
        repo=Repository(pool,owner.scope)
        run,mid,cid=start(make,repo,[ref(source)])
        root=run.snapshot['roots'][0]['handle']
        assert run.execute('outline',{'root_handle':root})['items']
        fh=next(i['handle'] for i in run.snapshot['items'] if i['type']=='file')
        result=run.execute('read',{'root_handle':root,'item_handles':[fh]})
        assert result['items'][0]['body']=='应用连接角色附件验证'
        assert '本次实际读取' in run.evidence_footer()
        assert KnowledgeRun.start(repo,conversation_id=cid,input_message_id=mid).id==run.id
        with repo.cursor() as c:
            c.execute("SELECT current_user,has_table_privilege(current_user,'public.kb_read_snapshots','UPDATE') AS can_update,has_table_privilege(current_user,'public.kb_read_receipts','DELETE') AS can_delete")
            identity=c.fetchone();assert identity['current_user']==role
            assert not identity['can_update'] and not identity['can_delete']
            c.execute("SELECT has_table_privilege(current_user,'public.kb_read_snapshots','UPDATE') AS allowed")
            assert not c.fetchone()['allowed']
        for scope in (make(1).scope,make(0,1).scope):
            foreign=Repository(pool,scope)
            with foreign.cursor() as c:
                c.execute('SELECT id FROM kb_read_snapshots WHERE id=%s',(run.id,))
                assert c.fetchone() is None
            with pytest.raises(AppException):KnowledgeRun.start(foreign,conversation_id=cid,input_message_id=mid)


@pytest.fixture(scope='module')
def current_snapshot_db(v3_db):
    make, actors = v3_db
    with psycopg.connect(**make.admin_args) as c:
        for name in ('307_knowledge_branch_drag.sql', '308_knowledge_canvas_undo.sql'):
            c.execute((Path(__file__).resolve().parents[1] / 'migrations' / name).read_text())
    return make, actors


def test_self_contained_default_skip_never_discards_explicit_refs_or_saved_snapshot(current_snapshot_db):
    make, _ = current_snapshot_db
    r = make()
    obj = document(r)
    # Persisted explicit refs outrank the host default-scope optimization.
    explicit, mid, cid = start(make, r, [ref(obj)])
    restored = KnowledgeRun.start(r, conversation_id=cid, input_message_id=mid, default_scope=False)
    assert restored.id == explicit.id
    # No refs and no saved snapshot: avoid the unrelated default corpus.
    empty, mid2, cid2 = start(make, r, [])
    assert empty is None
    assert KnowledgeRun.start(r, conversation_id=cid2, input_message_id=mid2, default_scope=False) is None
    # If a later instruction entered knowledge, subsequent recovery must restore
    # that frozen snapshot even if the original input was self-contained.
    run = KnowledgeRun.start(r, conversation_id=cid2, input_message_id=mid2, default_scope=True)
    assert run is not None
    replay = KnowledgeRun.start(r, conversation_id=cid2, input_message_id=mid2, default_scope=False)
    assert replay.id == run.id


@pytest.mark.asyncio
async def test_real_runtime_host_scope_cannot_be_reopened_by_legacy_selector(current_snapshot_db, monkeypatch):
    from types import SimpleNamespace
    from core.config import get_settings
    from services.handlers.context_snapshot import ContextAnchor
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    settings = get_settings().model_copy(update={'knowledge_derivation_enabled': True, 'knowledge_default_scope_enabled': True})
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('api.routes.knowledge.enabled', lambda ctx: True)
    make, _ = current_snapshot_db
    r = make()
    r.initialize()
    document(r)
    _, mid, cid = start(make, r, [])
    h = SimpleNamespace(db=SimpleNamespace(pool=r.pool), org_id=r.scope.org_id, _personal_context_allowed=True)
    anchor = ContextAnchor(task_id=str(uuid4()), conversation_id=cid, turn_id=str(uuid4()),
        input_message_id=mid, base_revision=0, through_message_id=None, org_id=r.scope.org_id)
    await prepare_knowledge_run(h, anchor, r.scope.actor_user_id, cid, question='你好', self_contained=True)
    assert h._knowledge_run is None
    # Different wording also cannot bind a default run before model tool use.
    await prepare_knowledge_run(h, anchor, r.scope.actor_user_id, cid, question='润色上一版', self_contained=False)
    assert h._knowledge_run is None
    actual = KnowledgeRun.start(r,conversation_id=cid,input_message_id=mid,default_scope=True,question='润色上一版',allow_self_contained=False)
    original = actual.id
    await prepare_knowledge_run(h, anchor, r.scope.actor_user_id, cid, question='你好', self_contained=True)
    assert h._knowledge_run.id == original


@pytest.mark.asyncio
async def test_full_prompt_greeting_skips_default_snapshot_but_restores_explicit_sources(v3_db,monkeypatch):
    from types import SimpleNamespace
    from core.config import get_settings
    from config.chat_tools import TOOL_SYSTEM_PROMPT
    from schemas.message import TextPart
    from services.handlers.context_snapshot import ContextAnchor
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    from services.prompt_builder.builder import PromptBuilder
    make,_=v3_db;r=make()
    run,input_id,conv=start(make,r,[])
    assert run is None
    settings=get_settings().model_copy(update={'knowledge_derivation_enabled':True,'knowledge_default_scope_enabled':True})
    monkeypatch.setattr('core.config.get_settings',lambda:settings)
    monkeypatch.setattr('api.routes.knowledge.enabled',lambda _:True)
    monkeypatch.setattr('services.knowledge_workspace.runtime.repository',lambda *_:r)
    messages=PromptBuilder._compose_messages(TOOL_SYSTEM_PROMPT,'工具权限','时间',[],None,
        SimpleNamespace(workspace_system_block='',attachments_system_block='',user_message={'role':'user','content':'你好'}))
    anchor=ContextAnchor(task_id=str(uuid4()),conversation_id=conv,turn_id=str(uuid4()),
        input_message_id=input_id,base_revision=0,through_message_id=None,org_id=r.scope.org_id)
    handler=SimpleNamespace(org_id=r.scope.org_id,db=object())
    await prepare_knowledge_run(handler,anchor,r.scope.actor_user_id,conv,question='你好',self_contained=True)
    assert handler._knowledge_run is None
    # A pinned source on the same greeting retains priority over default-scope routing.
    obj=document(r)
    pinned,new_input,new_conv=start(make,r,[ref(obj)])
    from dataclasses import replace
    await prepare_knowledge_run(handler,replace(anchor,input_message_id=new_input,conversation_id=new_conv),
        r.scope.actor_user_id,new_conv,question='你好',self_contained=True)
    assert handler._knowledge_run.id==pinned.id
    assert handler._knowledge_run.snapshot['roots']==pinned.snapshot['roots']


def test_default_scope_can_defer_snapshot_but_explicit_and_saved_versions_cannot(current_snapshot_db):
    from services.knowledge_workspace.answer_policy import DeferredKnowledgeScope
    make,_=current_snapshot_db;r=make();r.initialize();obj=document(r)
    _,message,conversation=start(make,r,[])
    deferred=KnowledgeRun.start(r,conversation_id=conversation,input_message_id=message,
        default_scope=True,question='公司规则是什么',defer_default=True,allow_self_contained=False)
    assert isinstance(deferred,DeferredKnowledgeScope)
    deferred.revalidate();assert deferred.grounding_sources() is None
    with psycopg.connect(**make.admin_args) as c:
        assert c.execute('SELECT count(*) FROM kb_read_snapshots WHERE input_message_id=%s',(message,)).fetchone()[0]==0
    # First real use freezes through the unchanged transaction. Replays restore
    # that exact snapshot even when the new chat entry requests deferral.
    actual=KnowledgeRun.start(r,conversation_id=conversation,input_message_id=message,
        default_scope=True,question='公司规则是什么',allow_self_contained=False)
    assert isinstance(actual,KnowledgeRun)
    restored=KnowledgeRun.start(r,conversation_id=conversation,input_message_id=message,
        default_scope=True,question='新的说法',defer_default=True)
    assert isinstance(restored,KnowledgeRun) and restored.id==actual.id and restored.snapshot==actual.snapshot
    pinned,new_input,new_conv=start(make,r,[ref(obj)])
    explicit=KnowledgeRun.start(r,conversation_id=new_conv,input_message_id=new_input,defer_default=True)
    assert isinstance(explicit,KnowledgeRun) and explicit.id==pinned.id


def test_deferred_policy_is_actor_bound_and_cannot_downgrade_new_explicit_refs(current_snapshot_db):
    from dataclasses import replace
    from services.knowledge_workspace.answer_policy import DeferredKnowledgeScope
    make,_=current_snapshot_db;r=make();r.initialize();obj=document(r)
    _,message,conversation=start(make,r,[])
    deferred=KnowledgeRun.start(r,conversation_id=conversation,input_message_id=message,
        default_scope=True,question='公司规则是什么',defer_default=True,allow_self_contained=False)
    assert isinstance(deferred,DeferredKnowledgeScope)
    with pytest.raises(AppException):replace(deferred,repo=make(1,0)).revalidate()
    with psycopg.connect(**make.admin_args) as c:
        c.execute('UPDATE messages SET knowledge_refs=%s WHERE id=%s',(json.dumps([ref(obj)]),message))
    with pytest.raises(AppException,match='知识引用'):deferred.revalidate()


@pytest.mark.asyncio
async def test_runtime_default_deferral_does_not_enter_program_retrieval(current_snapshot_db,monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from core.config import get_settings
    from services.handlers.context_snapshot import ContextAnchor
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    from services.knowledge_workspace.answer_policy import DeferredKnowledgeScope
    from services.knowledge_workspace.answer_plan import prepare
    make,_=current_snapshot_db;r=make();r.initialize();obj=document(r)
    _,message,conversation=start(make,r,[])
    settings=get_settings().model_copy(update={'knowledge_derivation_enabled':True,'knowledge_default_scope_enabled':True})
    monkeypatch.setattr('core.config.get_settings',lambda:settings)
    monkeypatch.setattr('api.routes.knowledge.enabled',lambda _:True)
    monkeypatch.setattr('services.knowledge_workspace.runtime.repository',lambda *_:r)
    monkeypatch.setattr('services.knowledge_workspace.answer_plan.collect',lambda *_:pytest.fail('pre-model retrieval'))
    anchor=ContextAnchor(task_id=str(uuid4()),conversation_id=conversation,turn_id=str(uuid4()),
        input_message_id=message,base_revision=0,through_message_id=None,org_id=r.scope.org_id)
    h=SimpleNamespace(org_id=r.scope.org_id,db=object())
    await prepare_knowledge_run(h,anchor,r.scope.actor_user_id,conversation,question='公司规则是什么',defer_default=True)
    assert h._knowledge_run is None and h._knowledge_answer_guard is None
    await prepare(h,SimpleNamespace(),SimpleNamespace())
    # The default strategy must not weaken a new explicitly pinned request.
    pinned,new_input,new_conv=start(make,r,[ref(obj)])
    await prepare_knowledge_run(h,replace(anchor,input_message_id=new_input,conversation_id=new_conv),
        r.scope.actor_user_id,new_conv,question='公司规则是什么',required=True,defer_default=True)
    assert h._knowledge_answer_guard is None and h._knowledge_run.id==pinned.id


def test_default_preparation_query_comparison_uses_same_native_source(current_snapshot_db):
    from contextlib import contextmanager
    import time
    from services.knowledge_workspace.answer_policy import DeferredKnowledgeScope
    make,_=current_snapshot_db;r=make();r.initialize();document(r)
    metrics={}
    for deferred in (False,True):
        _,mid,cid=start(make,r,[]);queries=[]
        class Cursor:
            def __init__(self,value):self.value=value
            def execute(self,query,*args,**kwargs):
                queries.append(str(query))
                return self.value.execute(query,*args,**kwargs)
            def __getattr__(self,name):return getattr(self.value,name)
        class Traced:
            @contextmanager
            def cursor(self):
                with r.cursor() as cursor:yield Cursor(cursor)
            def __getattr__(self,name):return getattr(r,name)
        begin=time.perf_counter()
        result=KnowledgeRun.start(Traced(),conversation_id=cid,input_message_id=mid,default_scope=True,
            question='公司规范如何',allow_self_contained=False,defer_default=deferred)
        elapsed=round((time.perf_counter()-begin)*1000,3)
        enumerations=sum('SELECT o.id,o.container_id,o.parent_id' in q for q in queries)
        with psycopg.connect(**make.admin_args) as c:
            snapshots=c.execute('SELECT count(*) FROM kb_read_snapshots WHERE input_message_id=%s',(mid,)).fetchone()[0]
        metrics['deferred' if deferred else 'baseline']={
            'scope_prepare_ms':elapsed,'sql_calls':len(queries),'object_enumerations':enumerations,'snapshots':snapshots}
        assert isinstance(result,DeferredKnowledgeScope) is deferred
        assert snapshots==(0 if deferred else 1)
        assert enumerations==(0 if deferred else 1)
    assert metrics['deferred']['sql_calls']<metrics['baseline']['sql_calls']
    # Component-local loopback evidence, not a live-provider or page latency SLO.
    print('LOCAL_PREPARATION_COMPARISON '+json.dumps(metrics))


@pytest.fixture
def read_range_run(monkeypatch):
    """Only synthetic snapshot data. Keep the real cursor, receipt and coverage logic."""
    from unittest.mock import MagicMock
    from services.knowledge_workspace import chat, navigation

    item = dict(type='file', id='obj', handle='file', root_handle='r', title='附件',
                binding_id='binding', revision=9, version_id='v9')
    owner = dict(type='object', id='obj', handle='node', root_handle='r', title='节点', revision=2)
    item['parent_id'] = owner['id']
    run = KnowledgeRun(MagicMock(), 'snap', dict(roots=[{'handle':'r'}], refs=[],
                       items=[item, owner], cursor_key='synthetic', read_protocol='hierarchical-v1'))
    cursor = run.repo.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {'enabled':False, 'id':'obj', 'version':{'version_id':'v9'}}
    monkeypatch.setattr(chat, 'check_roots', lambda *a, **kw: None)
    monkeypatch.setattr(navigation, 'guard_read', lambda *a: None)
    monkeypatch.setattr(navigation, 'entered', lambda *a: {})
    view = {'text_status':'ready', 'extracted_text':'样本'}
    monkeypatch.setattr(run, '_file_view', lambda *a: view)
    return run, cursor, view, {'root_handle':'r', 'item_handles':['file']}


@pytest.mark.parametrize('status,text,expected', [
    ('ready', '完整', 'complete'), ('truncated', '可见部分', 'partial'),
    ('failed', '', 'unavailable'), ('unsupported', '', 'unavailable'),
])
def test_file_read_range_matches_receipt(read_range_run, status, text, expected):
    run, cursor, view, args = read_range_run
    view.update(text_status=status, extracted_text=text)
    result = run.execute('read', args)
    receipt, = [c.args[1] for c in cursor.execute.call_args_list
                if c.args[0].startswith('INSERT INTO public.kb_read_receipts')]
    state = 'body_complete' if expected == 'complete' else 'body_partial'
    assert receipt == ('snap', 'file', state, 0, len(text))
    item, = result['items']
    assert item['status'] == expected and item['body'] == text and not item['next_cursor']
    assert (item['start_offset'], item['end_offset']) == (0, len(text))
    assert result['coverage']['complete'] is (expected == 'complete')
    assert 'workspace_path' not in item


def test_read_range_tail_and_revalidation(read_range_run):
    run, cursor, view, args = read_range_run
    view['extracted_text'] = '甲' * 8000 + '乙' * 8000 + '末段'
    first = run.execute('read', args)['items'][0]
    middle = run.execute('read', dict(args, cursor=first['next_cursor']))['items'][0]
    resume = dict(args, cursor=middle['next_cursor'])
    result = run.execute('read', resume)
    last, = result['items']
    assert not last['next_cursor'] and not result['coverage']['complete']
    assert first['body'] + middle['body'] + last['body'] == view['extracted_text']
    for page, start in zip((first, middle, last), (0, 8000, 16000)):
        assert page['source']['revision'] == 9 and page['status'] == 'partial'
        assert (page['start_offset'], page['end_offset']) == (start, start + len(page['body']))
    cursor.fetchall.return_value = [{'item_handle':'file', 'start_offset':p['start_offset'],
                                     'end_offset':p['end_offset']} for p in (first, last)]
    cursor.fetchone.return_value['body'] = '节点'
    cursor.fetchall.return_value.append(dict(item_handle='node', start_offset=0, end_offset=2))
    assert not run._coverage(cursor, run.snapshot['items'])['full_framework_ready']
    cursor.fetchall.return_value.insert(1, dict(item_handle='file', start_offset=8000, end_offset=16000))
    assert run._coverage(cursor, run.snapshot['items'])['full_framework_ready']
    with pytest.raises(AppException, match='分页条件'):
        run.execute('read', dict(resume, context=True))
    cursor.execute.reset_mock()
    for version in ({'version_id':'v10'}, None):
        cursor.fetchone.return_value['version'] = version
        with pytest.raises(AppException) as error:
            run.execute('read', resume)
        assert error.value.code == 'KNOWLEDGE_NOT_FOUND'
    assert not any(c.args[0].startswith('INSERT INTO public.kb_read_receipts')
                   for c in cursor.execute.call_args_list)


@pytest.mark.parametrize('state,start,end,shown', [
    ('file_materialized', 0, 0, False), ('body_partial', 0, 0, False),
    ('body_complete', 0, 0, False), ('body_partial', 1, 2, True),
    ('body_complete', 0, 2, True),
])
def test_read_range_footer_requires_body_text(read_range_run, state, start, end, shown):
    run, cursor, _, _ = read_range_run
    row = dict(item_handle='file', start_offset=start, end_offset=end)

    def fetch():
        sql = cursor.execute.call_args.args[0]
        if 'state IN' in sql:
            if f"'{state}'" not in sql or ('end_offset>start_offset' in sql.replace(' ', '') and end <= start):
                return []
        return [row]

    cursor.fetchall.side_effect = fetch
    footer = run.evidence_footer()
    assert ('本次实际读取' in footer) is shown
    assert ('尚未读取' in footer) is not shown
    assert ('/knowledge?' in footer) is shown


@pytest.mark.asyncio
async def test_read_cursor_refusal_is_safe_and_does_not_materialize(read_range_run, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.agent.tool_executor import ToolExecutor

    run, cursor, view, args = read_range_run
    view['extracted_text'] = '字' * 8001
    token = run.execute('read', args)['items'][0]['next_cursor']
    cursor.execute.reset_mock()
    materialize = Mock(side_effect=AssertionError('unexpected materialization'))
    monkeypatch.setattr('services.knowledge_workspace.materialize.materialize', materialize)
    executor = SimpleNamespace(knowledge_run=run, personal_context_allowed=True)
    handle = ToolExecutor._knowledge_handler(executor, 'read')
    for invalid in (dict(args, cursor=token, context=True), dict(args, cursor='bad-secret'),
                    dict(args, cursor=token, item_handles=['file','file'])):
        result = await handle(dict(invalid, materialize=True))
        assert result.status == 'error' and result.metadata['retryable'] is False
        assert result.summary == result.error_message == '分页条件已改变或游标无效。保持原查询条件继续，或省略cursor重新查询。'
        assert not getattr(run, 'knowledge_used', False)
    materialize.assert_not_called()
    assert not any(c.args[0].startswith('INSERT INTO public.kb_read_receipts')
                   for c in cursor.execute.call_args_list)
    result = await handle(dict(args, cursor=token))
    assert result.status == 'success' and run.knowledge_used
    assert json.loads(result.summary)['items'][0]['body'] == '字'


@pytest.mark.asyncio
async def test_cursor_refusal_does_not_swallow_other_errors(read_range_run, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.agent.tool_executor import ToolExecutor
    from services.knowledge_workspace.chat import InvalidKnowledgeCursor

    run, _, _, args = read_range_run
    executor = SimpleNamespace(knowledge_run=run, personal_context_allowed=True)
    for action, error in (
        ('read', AppException('KNOWLEDGE_INVALID_CURSOR', 'ordinary fault')),
        ('read', InvalidKnowledgeCursor('OTHER_ERROR', 'other fault')),
        ('outline', InvalidKnowledgeCursor('KNOWLEDGE_INVALID_CURSOR', 'other action')),
        ('search', InvalidKnowledgeCursor('KNOWLEDGE_INVALID_CURSOR', 'other action')),
    ):
        monkeypatch.setattr(run, 'execute', Mock(side_effect=error))
        with pytest.raises(AppException) as caught:
            await ToolExecutor._knowledge_handler(executor, action)(args)
        assert caught.value is error and not getattr(run, 'knowledge_used', False)
    monkeypatch.setattr(run, 'execute', Mock(side_effect=InvalidKnowledgeCursor(
        'KNOWLEDGE_INVALID_CURSOR', 'private-detail')))
    result = await ToolExecutor._knowledge_handler(executor, 'read')(args)
    assert result.status == 'error' and 'private-detail' not in str(result)
    assert not getattr(run, 'knowledge_used', False)


@pytest.mark.parametrize('duplicate', [False, True])
def test_attachment_owner_must_be_unique_in_root(read_range_run, duplicate):
    run, cursor, _, args = read_range_run
    owner = run.snapshot['items'][1]
    run.snapshot['items'].append(dict(owner, root_handle='foreign', handle='unrelated'))
    if duplicate:
        run.snapshot['items'].append(dict(owner, handle='duplicate'))
    else:
        run.snapshot['items'].remove(owner)
    with pytest.raises(AppException) as error:
        run.execute('read', args)
    assert error.value.code == 'KNOWLEDGE_NOT_FOUND'
    assert not any(c.args[0].startswith('INSERT INTO public.kb_read_receipts')
                   for c in cursor.execute.call_args_list)


@pytest.mark.parametrize('sequence', ['direct', 'node_first', 'mixed'])
@pytest.mark.parametrize('case', ['normal', 'long', 'revoked'])
def test_attachment_owner_ancestor_rule(read_range_run, monkeypatch, sequence, case):
    from services.knowledge_workspace import navigation

    run, cursor, _, args = read_range_run
    file, node = run.snapshot['items']
    node['parent_id'] = 'parent'
    parent = dict(node, id='parent', handle='parent', parent_id='root')
    rule = dict(node, id='rule', handle='rule', kind='rule', revision=4, title='规则')
    run.snapshot['items'].extend([parent, rule, dict(rule, id='other', handle='other', parent_id='sibling'),
                                  dict(node, root_handle='foreign', handle='foreign', parent_id='sibling')])
    monkeypatch.setattr(navigation, 'reveal', lambda *a: None)
    text = '限制' * (2100 if case == 'long' else 2)

    def fetch():
        sql, *params = cursor.execute.call_args.args
        if sql.startswith('SELECT id FROM public.kb_objects') and params[0][0] == 'rule' and case == 'revoked':
            return None
        if sql.startswith('SELECT body FROM public.kb_object_versions'):
            return {'body': {('obj', 2): '节点', ('rule', 4): text}[params[0]]}
        return {'enabled': False, 'id': 'obj', 'version': {'version_id': 'v9'}}

    cursor.fetchone.side_effect = fetch
    if sequence == 'mixed':
        args = dict(args, item_handles=['node', 'file'])
    if sequence == 'node_first':
        if case == 'revoked':
            with pytest.raises(AppException):
                run.execute('read', dict(args, item_handles=['node']))
        else:
            assert run.execute('read', dict(args, item_handles=['node']))['items'][0]['rules']
        cursor.execute.reset_mock()
    if case == 'revoked':
        with pytest.raises(AppException) as error:
            run.execute('read', args)
        assert error.value.code == 'KNOWLEDGE_NOT_FOUND'
        return
    result = run.execute('read', args)
    if sequence == 'mixed':
        first, item = result['items']
        assert first['content_scope'] == 'node_only' and first['source']['revision'] == 2
        assert first['body'] == '节点' and first['rules'] == item['rules']
    else:
        item, = result['items']
    budget = 4000 // len(args['item_handles'])
    shown, = item['rules']
    assert item['body'] == '样本' and item['source']['revision'] == 9
    assert shown['source']['revision'] == 4 and shown['handle'] == 'rule'
    assert shown['body'] == text[:budget] and shown['truncated'] is (case == 'long')
    assert item['rules_complete'] is result['coverage']['complete'] is (case == 'normal')
    state = 'body_partial' if case == 'long' else 'body_complete'
    assert ('snap', 'rule', state, 0, len(text[:budget])) in [
        c.args[1] for c in cursor.execute.call_args_list if c.args[0].startswith('INSERT INTO public.kb_read_receipts')]


def test_read_projects_only_authorized_object_links(read_range_run, monkeypatch):
    run, cursor, _, args = read_range_run
    file, node = run.snapshot['items']
    link = dict(handle='edge', root_handle='r', source_object_id='obj',
                target_object_id='hidden-target', relation_type='reference')
    run.snapshot['links'] = [link, dict(link, root_handle='foreign', handle='other-root'),
                             dict(link, source_object_id='other', handle='other-source')]
    cursor.fetchone.return_value['body'] = '来源'
    result = run.execute('read', dict(args, item_handles=['node', 'file']))
    shown, attachment = result['items']
    assert shown['links'] == [{'handle': 'edge', 'relation_type': 'reference'}]
    assert 'hidden-target' not in str(result) and not attachment.get('links')
    assert any(c.args[0].startswith('INSERT INTO public.kb_read_receipts') and c.args[1][1] == 'node'
               for c in cursor.execute.call_args_list)
    node.update(support_only=True, rule_for=['obj'])
    assert not run.execute('read', dict(args, item_handles=['node']))['items'][0].get('links')
    node.update(support_only=False, reference_only=True)
    authorized = cursor.fetchone.return_value
    cursor.fetchone.side_effect = lambda: (
        None if 'reference_followed' in cursor.execute.call_args.args[0] else authorized
    )
    with pytest.raises(AppException) as error:
        run.execute('read', dict(args, item_handles=['node']))
    assert error.value.code == 'KNOWLEDGE_FOLLOW_REFERENCE_FIRST'
    cursor.fetchone.side_effect = None
    assert run.execute('read', dict(args, item_handles=['node']))['items'][0]['links'] == shown['links']
    generated = dict(node, type='generated', handle='derived', reference_only=False,
                     generation_id='g', chunk_id='chunk')
    run.snapshot['items'].append(generated)
    monkeypatch.setattr(run, '_generated_document', lambda *a: {})
    monkeypatch.setattr(run, '_generated_text', lambda *a: '派生文字')
    assert not run.execute('read', dict(args, item_handles=['derived']))['items'][0].get('links')
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: {'stop_reason': 'budget_exhausted'})
    assert run.execute('read', dict(args, item_handles=['node'])) == {'stop_reason': 'budget_exhausted'}
