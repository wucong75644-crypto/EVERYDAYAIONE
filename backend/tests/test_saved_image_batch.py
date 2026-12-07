"""Saved-selection batching must keep native image effects and transcripts intact."""
import copy
import json
from unittest.mock import AsyncMock
import pytest
from services.task_execution import image_batch as batch
from services.task_execution import content_objects as co
from services.task_execution.contracts import TaskError
from services.handlers.chat import content_tools
from services.handlers.chat.execution_engine import _build_replay_context
from tests.test_content_objects import registered, ref
from tests.semantic_fixtures import semantic_request
from tests.model_update_fixtures import call
from tests.test_chat_image_lifecycle_postgres import isolated_db, facts  # noqa: F401
from tests.test_model_directed_loop import execute
from services.tools.catalog import build_tool_catalog


async def case():
    r,p,h,q,row = await registered()
    q = semantic_request(q, 'execute_saved', target={'kind':'content','basis':'explicit_reference',
        'artifact_id':row['artifact_id'],'revision':row['revision'],'item_indices':[1,2,3]})
    tools = content_tools.model_tools([build_tool_catalog().require('generate_image').to_schema()],
        saved_text_available=True, reuse_source=True)
    offered = batch.offer(r,q,p,tools)
    p.content_visible_tools = {t['function']['name']:t['function'] for t in offered}
    from services.task_execution.reference_boundary import for_runtime, NativeContext
    boundary=for_runtime(r)
    boundary.register_context(NativeContext({'saved_groups':[row]}))
    c = call(batch.NAME, boundary.value({'items':[{'content_source':{'artifact_id':row['artifact_id'],'revision':row['revision'],'item_index':i}} for i in [1,2,3]]}), 'batch')
    return r,p,h,q,row,c


@pytest.mark.asyncio
async def test_batch_is_offered_only_for_explicit_multiple_saved_selection():
    r,p,h,q,row,c = await case()
    assert batch.NAME in p.content_visible_tools and 'generate_image' not in p.content_visible_tools
    for intent, indices in [('edit',[1,2,3]),('generate',[1]),('write',[1,2,3])]:
        other=semantic_request(q,intent,target={'kind':'content','basis':'explicit_reference',
            'artifact_id':row['artifact_id'],'revision':row['revision'],'item_indices':indices})
        tools=[p.batch_image_single_tool]
        assert batch.offer(r,other,p,tools)==tools


@pytest.mark.asyncio
async def test_prepare_freezes_all_sources_and_stable_native_ids():
    r,p,h,q,row,c = await case()
    record=await batch.prepare(r,q,p,c)
    assert len(record['native_calls'])==3 and not record['errors']
    assert len({c['id'] for c in record['native_calls']})==3
    for child in record['native_calls']:
        source=json.loads(child['arguments'])['content_source']
        assert source['revision']==row['revision'] and source['sha256']==row['sha256']
    assert record==await batch.prepare(r,q,p,c)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('indices',[[1,2],[1,1,3],[3,2,1],[1,2,4]])
async def test_batch_cannot_omit_duplicate_reorder_or_expand_user_selection(indices):
    r,p,h,q,row,c=await case()
    from services.task_execution.reference_boundary import for_runtime
    c['arguments']=json.dumps(for_runtime(r).value({'items':[{'content_source':{'artifact_id':row['artifact_id'],'revision':row['revision'],'item_index':i}} for i in indices]}))
    await execute(r,p,h,q,[c])
    result=json.loads(p.messages[-1]['content'])
    assert result['accepted'] is False
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_projects_one_outer_pair_and_keeps_native_recovery_pairs():
    r,p,h,q,row,c=await case()
    record=await batch.prepare(r,q,p,c)
    outer=[{'role':'assistant','tool_calls':[{'id':'batch','type':'function','function':{'name':batch.NAME,'arguments':c['arguments']}}]}]
    native=[{'role':'assistant','tool_calls':[{'id':record['native_calls'][0]['id'],'function':{'name':'generate_image','arguments':'{}'}}]}]
    messages=batch.BatchMessages(native,outer,record)
    payload=_build_replay_context(messages,[],0)
    assert payload['messages']==outer
    assert payload[batch.KEY]['native_messages']==native
    r.checkpoint_base[batch.KEY]=payload[batch.KEY]
    assert batch.read(r)['native_calls']==record['native_calls']
    r.checkpoint_base[batch.KEY]['native_calls'][0]['id']='changed'
    with pytest.raises(TaskError,match='CHECKPOINT_CHANGED'):batch.read(r)

@pytest.mark.asyncio
@pytest.mark.parametrize('available_budget',[300,1])
async def test_six_saved_images_reach_native_dispatch_in_one_tool_turn(monkeypatch,mock_db,available_budget):
    from types import SimpleNamespace
    from services.agent.agent_result import AgentResult
    from services.tools.catalog import build_capability_catalog
    from tests.test_content_objects import document
    from tests.semantic_fixtures import observed_revision
    from tests.test_model_directed_loop import case as actor_case
    from services.handlers.chat_image_request import validate_single_image_request
    r,p,h,q=actor_case();p.content_controls_available=True
    doc=document();doc['items']*=2
    for i,item in enumerate(doc['items']): item['materials']=[]
    await execute(r,p,h,q,[call(co.SAVE,{'document':doc},'save-six')])
    row,=co.catalog(r.task_execution_state);observed_revision(r,q,row)
    q=semantic_request(q,'generate',target={'kind':'content','basis':'explicit_reference',
        'artifact_id':row['artifact_id'],'revision':row['revision'],'item_indices':list(range(1,7))})
    tools=content_tools.model_tools([build_tool_catalog().require('generate_image').to_schema()],saved_text_available=True,reuse_source=True)
    tools=batch.offer(r,q,p,tools);p.content_visible_tools={t['function']['name']:t['function'] for t in tools}
    mock_db.set_table_data('tasks',[{'id':r.task_id,'user_id':q.user_id,'org_id':None,'conversation_id':q.conversation_id,'request_params':{'_media_budget_v1':{'max_credits':available_budget}}}])
    h.db=mock_db;h.org_id=None
    r.task_operation_store=SimpleNamespace(registry=build_capability_catalog())
    async def prepare_request(args,state,call_id,**kwargs):
        normalized=validate_single_image_request({k:v for k,v in args.items() if k not in {'source_prompt','size_requirement'}},0)
        return {**args, **{k:normalized[k] for k in ('model','resolution','output_format','aspect_ratio')}},[],None
    r.task_image_resource_resolver=SimpleNamespace(prepare_request=prepare_request)
    from uuid import uuid4
    dispatched=[]
    async def dispatch(calls,*args,**kwargs):
        dispatched.extend(calls)
        return [(c,AgentResult('accepted',metadata={'accepted':True,'completed':False,
            'task_id':str(uuid4()),'message_id':str(uuid4())}),False,'accepted') for c in calls]
    h._execute_tool_calls.side_effect=dispatch
    c=call(batch.NAME,{'items':[{'content_source':{'artifact_id':row['artifact_id'],'revision':row['revision'],'item_index':i}} for i in range(1,7)]},'six')
    await execute(r,p,h,q,[c])
    if available_budget == 1:
        assert not dispatched
        h._execute_tool_calls.assert_not_awaited()
        assert 'IMAGE_BATCH_BUDGET_EXCEEDED' in p.messages[-1]['content']
        return
    assert len(dispatched)==6, p.messages[-1]
    assert h._execute_tool_calls.await_count==1
    assert len({c['id'] for c in dispatched})==6
    assert all(json.loads(c['arguments'])['mode']=='text_to_image' for c in dispatched)
    from services.task_execution.pending_batch import pending_calls
    assert not pending_calls(p.messages)[0]
    assert p.messages[-1]['tool_call_id']=='six'
    result=json.loads(p.messages[-1]['content'])
    assert len(result['items'])==6
    assert not any(m.get('tool_call_id','').startswith('image-batch:') for m in p.messages)

async def run_envelope(r,p,h,q,c,native,*,recover=False):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    return await batch.execute(handler=h,request=q,prepared=p,runtime=r,calls=[c],blocks=[],
        sink=CollectingExecutionSink(),turn=0,turn_text='',cancellation_event=r.cancellation_event,
        next_model_round=1,totals=StreamTotals(),execute_native=native,
        build_checkpoint=_build_replay_context,assistant_message=_assistant_tool_message,recovery_only=recover)


def budget_db(mock_db,r,q):
    mock_db.set_table_data('tasks',[{'id':r.task_id,'user_id':q.user_id,'org_id':None,
        'conversation_id':q.conversation_id,'request_params':{}}])
    return mock_db


@pytest.mark.asyncio
async def test_recovery_after_native_acceptance_reuses_identity_and_never_resamples(monkeypatch,mock_db):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    from services.conversation_commands import SafePoint
    r,p,h,q,row,c=await case();h.db=budget_db(mock_db,r,q);h.org_id=None
    checkpoints=[]
    async def capture(point,payload):checkpoints.append(copy.deepcopy(payload));return {'outcome':'saved'}
    r._replay_checkpoint_callback=capture
    effects=set(); crash=True
    async def native(**kw):
        nonlocal crash
        inner=kw['prepared'];calls=kw['calls']
        if not kw['assistant_already_present']:
            inner.messages.append(_assistant_tool_message('',calls))
            await r.safe_point(SafePoint.BEFORE_TOOL,replay_payload=_build_replay_context(inner.messages,[],0))
        for child in calls:
            # Fake the existing durable invocation/child ledger: same ID replays.
            if kw['recovery_only'] and child['id'] not in effects:
                inner.messages.append({'role':'tool','tool_call_id':child['id'], 'content':'ACTOR_RECOVERY_UNRECORDED_EFFECT: not resubmitted'})
                continue
            effects.add(child['id'])
            if crash:
                crash=False
                raise RuntimeError('worker exited after committed acceptance')
            inner.messages.append({'role':'tool','tool_call_id':child['id'],'content':'original receipt '+child['id']})
    with pytest.raises(RuntimeError,match='worker exited'):
        await run_envelope(r,p,h,q,c,native)
    first=next(iter(effects));payload=checkpoints[-1]
    assert payload['messages'][-1]['tool_calls'][0]['function']['name']==batch.NAME
    assert batch.KEY in payload and len(payload[batch.KEY]['native_calls'])==3
    # Restart from the real saved outer transcript + nested native checkpoint.
    p.messages=copy.deepcopy(payload['messages']);r.checkpoint_base=copy.deepcopy(payload)
    monkeypatch.setattr(batch,'prepare',AsyncMock(side_effect=AssertionError('must not re-plan')))
    await run_envelope(r,p,h,q,c,native,recover=True)
    assert first in effects and len(effects)==1
    assert p.messages[-1]['tool_call_id']==c['id']
    assert len(json.loads(p.messages[-1]['content'])['items'])==3
    assert not any(m.get('tool_call_id','').startswith('image-batch:') for m in p.messages)


@pytest.mark.asyncio
async def test_partial_rejection_preserves_other_receipts_and_duplicate_envelope_does_not_dispatch(mock_db):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    r,p,h,q,row,c=await case();h.db=budget_db(mock_db,r,q);h.org_id=None
    calls_seen=[]
    async def native(**kw):
        inner=kw['prepared'];calls=kw['calls'];calls_seen.extend(calls)
        inner.messages.append(_assistant_tool_message('',calls))
        for i,child in enumerate(calls):
            inner.messages.append({'role':'tool','tool_call_id':child['id'],
                'content':json.dumps({'accepted':i!=1,'message':'failed item' if i==1 else 'original receipt'})})
    await run_envelope(r,p,h,q,c,native)
    original=p.messages[-1]['content'];assert len(calls_seen)==3
    c2={**c,'id':'another-model-id'}
    await run_envelope(r,p,h,q,c2,native)
    assert len(calls_seen)==3
    assert p.messages[-1]['content']==original and p.messages[-1]['tool_call_id']=='another-model-id'


@pytest.mark.asyncio
async def test_budget_includes_earlier_acceptances_and_retries_and_stops_whole_group(mock_db):
    r,p,h,q,row,c=await case();record=await batch.prepare(r,q,p,c)
    h.db=budget_db(mock_db,r,q);h.org_id=None
    mock_db.set_table_data('tasks',[{'id':r.task_id,'user_id':q.user_id,'org_id':None,
        'conversation_id':q.conversation_id,'request_params':{
            '_media_budget_v1':{'requests':13,'reserved_credits':290},
            '_media_retry_budget_v1':{'reserved_credits':9}}}])
    native=AsyncMock()
    with pytest.raises(TaskError,match='IMAGE_BATCH_BUDGET_EXCEEDED'):
        await batch.check_budget(h,q,record)
    native.assert_not_awaited()
    assert batch.KEY not in r.checkpoint_base


@pytest.mark.asyncio
async def test_cancelled_group_never_reaches_native_dispatch(mock_db):
    from services.conversation_state import ConversationStopRequested
    r,p,h,q,row,c=await case();h.db=budget_db(mock_db,r,q);h.org_id=None
    r.cancellation_event.set();native=AsyncMock()
    with pytest.raises(ConversationStopRequested):await run_envelope(r,p,h,q,c,native)
    native.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabling_feature_keeps_single_offer_and_does_not_disable_old_manifest(monkeypatch):
    from core.config import get_settings
    r,p,h,q,row,c=await case();record=await batch.prepare(r,q,p,c)
    monkeypatch.setattr(get_settings(),'chat_image_batch_enabled',False)
    tools=[p.batch_image_single_tool]
    assert batch.offer(r,q,p,tools)==tools
    r.checkpoint_base[batch.KEY]=record
    assert batch.read(r)==record

@pytest.mark.asyncio
async def test_batch_scope_refuses_old_per_image_model_loop_before_business_io():
    r,p,h,q,row,c=await case()
    single=call('generate_image',{'content_source':{'artifact_id':row['artifact_id'],'revision':1,'item_index':1}},'single')
    await execute(r,p,h,q,[single])
    assert 'IMAGE_BATCH_SINGLE_CALL_REQUIRED' in p.messages[-1]['content']
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_edit_and_unknown_previous_result_are_not_batch_candidates():
    from services.task_execution.inline_image_action import previous_result_task
    r,p,h,q,row,c=await case()
    q=semantic_request(q,'edit',target={'kind':'content','basis':'explicit_reference',
        'artifact_id':row['artifact_id'],'revision':row['revision'],'item_indices':[1,2,3]})
    assert batch.selected(r,q) is None
    assert previous_result_task(r.task_execution_state) is None
    assert batch.offer(r,q,p,[p.batch_image_single_tool])==[p.batch_image_single_tool]


@pytest.mark.asyncio
async def test_scope_or_saved_version_change_stops_before_any_native_submission():
    r,p,h,q,row,c=await case()
    args=json.loads(c['arguments']);args['items'][1]['content_source']['revision']=99
    c['arguments']=json.dumps(args)
    await execute(r,p,h,q,[c])
    assert 'IMAGE_BATCH_SOURCE_CHANGED' in p.messages[-1]['content']
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_cannot_replace_native_image_with_another_tool(mock_db):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    r,p,h,q,row,c=await case();record=await batch.prepare(r,q,p,c)
    record['native_messages']=[_assistant_tool_message('',[{'id':record['native_calls'][0]['id'],'name':'web_search','arguments':'{}'}])]
    r.checkpoint_base[batch.KEY]=record
    p.messages.append(_assistant_tool_message('',[c]));native=AsyncMock()
    with pytest.raises(TaskError,match='RECOVERY_CALL_CHANGED'):
        await run_envelope(r,p,h,q,c,native,recover=True)
    native.assert_not_awaited()


@pytest.mark.asyncio
async def test_unaccepted_request_repairs_are_bounded():
    r,p,h,q,row,c=await case()
    args=json.loads(c['arguments']);args['items']=args['items'][:2];c['arguments']=json.dumps(args)
    await execute(r,p,h,q,[c])
    await execute(r,p,h,q,[{**c,'id':'second-correction'}])
    assert '已停止提交' in h._tool_result_stop_reason
    h._execute_tool_calls.assert_not_awaited()

@pytest.mark.asyncio
async def test_actual_model_loop_offers_one_batch_for_execute_saved_selection(monkeypatch):
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    r,p,h,q,row,c=await case()
    p.core_tools=[p.batch_image_single_tool]
    class ReachedModel(Exception):pass
    async def model(prepared,tools,*args,**kwargs):
        names={t['function']['name'] for t in tools}
        assert batch.NAME in names
        assert 'generate_image' not in names
        raise ReachedModel()
    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn',model)
    with pytest.raises(ReachedModel):
        await _run_loop(handler=h,request=q,prepared=p,runtime=r,blocks=[],sink=CollectingExecutionSink(),
            totals=StreamTotals(),cancellation_event=r.cancellation_event)
    h._execute_tool_calls.assert_not_awaited()

@pytest.mark.asyncio
async def test_short_model_references_freeze_native_versions_without_leaking_handles_into_jobs():
    from services.task_execution.reference_boundary import for_runtime
    r,p,h,q,row,c=await case()
    r.checkpoint_base['_request_context_v1']={'image_reference_version':1,'input_message_id':'this-input','requests':[]}
    args={'items':[{'content_source':{'artifact_id':row['artifact_id'],'revision':row['revision'],'item_index':i}} for i in [1,2,3]]}
    model=for_runtime(r).value(args)
    assert 'content_ref' in model['items'][0]['content_source']
    c['arguments']=json.dumps(model)
    record=await batch.prepare(r,q,p,c)
    for child in record['native_calls']:
        ref=json.loads(child['arguments'])['content_source']
        assert ref['artifact_id']==row['artifact_id'] and ref['sha256']==row['sha256']
        assert 'content_ref' not in ref


@pytest.mark.asyncio
async def test_stable_batch_child_ids_are_idempotent_under_real_sql_contention(monkeypatch, facts):
    from concurrent.futures import ThreadPoolExecutor
    from services.handlers.chat_image_request import freeze_image_request
    from tests.test_chat_image_lifecycle_postgres import accept, connection
    r,p,h,q,row,c=await case()
    record=await batch.prepare(r,q,p,c)
    # Use the real runtime-role RPC and fencing, with deterministic batch IDs.
    snapshots=[freeze_image_request({'mode':'text_to_image','prompt':f'item-{i}'},[],
        origin={**facts['snapshot']['origin'],'tool_call_id':child['id']},max_requests=15,max_credits=100)
        for i,child in enumerate(record['native_calls'])]
    with ThreadPoolExecutor(max_workers=6) as pool:
        receipts=list(pool.map(lambda snapshot:accept(facts,snapshot),snapshots+snapshots))
    assert len({r['task_id'] for r in receipts})==3
    assert sum(r['outcome']=='accepted' for r in receipts)==3
    with connection(facts) as db:
        params=db.execute('SELECT request_params FROM tasks WHERE id=%s',(facts['parent'],)).fetchone()[0]
        assert params['_media_budget_v1']['requests']==3
        assert params['_media_budget_v1']['reserved_credits']==sum(s['estimated_credits'] for s in snapshots)
        assert params['actor_checkpoint']=='preserve'

@pytest.mark.asyncio
async def test_final_budget_uses_resolved_high_resolution_not_a_cheap_default(mock_db):
    from types import SimpleNamespace
    from services.handlers.chat_image_request import validate_single_image_request
    r,p,h,q,row,c=await case();h.org_id=None
    base={'mode':'text_to_image','prompt':'frozen saved prompt','aspect_ratio':'1:1','output_format':'png'}
    low=validate_single_image_request({**base,'resolution':'1K'},0)['estimated_credits']
    high=validate_single_image_request({**base,'resolution':'4K'},0)['estimated_credits']
    assert high > low
    h.db=budget_db(mock_db,r,q)
    mock_db.set_table_data('tasks',[{'id':r.task_id,'user_id':q.user_id,'org_id':None,
        'conversation_id':q.conversation_id,'request_params':{'_media_budget_v1':{'max_credits':low}}}])
    state=r.task_execution_state
    r.task_execution_state=SimpleNamespace(artifacts=[SimpleNamespace(source_call_id='resolved',
        validations=('image.direct.recipe',),inline_text=json.dumps({'normalized':{**base,'resolution':'4K'},'resolved':[]}))])
    reason=await batch.native_budget_error(r,h,q,[{'id':'resolved'}])
    assert 'IMAGE_BATCH_BUDGET_EXCEEDED' in reason
    r.task_execution_state=state
