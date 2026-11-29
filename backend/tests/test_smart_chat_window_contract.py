"""Current-input contracts survive correction, handoff and native image completion."""
import base64
import copy
import json
import zlib
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from schemas.message import TextPart, serialize_content_parts
from services.handlers.chat.smart_chat_contract import ChatContract, for_entry
from services.handlers.chat import existing_image_delivery as display, content_tools
from services.task_execution import request_resolution as rr
from services.task_execution.image_completion_policy import completion_decision
from services.task_execution.request_window import input_revision
from services.task_execution.reference_boundary import ModelReferenceBoundary
from services.task_execution.image_reference_catalog import for_runtime
from services.agent.image.ecommerce_planner.workflow import ImageRequestContext, classify_current_window
from services.agent.image.ecommerce_planner import workflow_contract


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['terminal', 'continue', 'missing_twice', 'missing_then_terminal', 'null', 'invalid_scope'])
async def test_router_correction_freeze_handoff_and_native_completion(monkeypatch, mode):
    from tests.test_image_completion_policy import completed_case
    from services.task_execution.followup import payload, FollowupObservation
    source, candidate, cp, task, children, failures = completed_case()
    cp['_request_resolution_v1']['action']['request_context'].pop('image_completion_scope')
    owner = task['delivery_context']['source_owner_task_id']
    mid = cp['_request_resolution_v1']['input_message_id']
    text = '做一张新图，做好后比较一下。' if mode == 'continue' else '做一张新图。'
    cp['_request_context_v1'].update(input_message_id=mid, requests=[{'message_id': mid, 'images': [], 'source_sha256':'a'*64}])
    r=N(task_id=owner, checkpoint_base=cp, task_user_changes=None, task_execution_state=source)
    q=N(content=[TextPart(text=text)], context_anchor=N(input_message_id=mid, base_revision=8))
    calls=[]
    async def route(**kwargs):
        calls.append(kwargs)
        parameters=kwargs['tools'][0]['function']['parameters']
        for example in parameters['examples']:
            Draft202012Validator(parameters).validate(example)
        args={'kind':'ordinary_image','mode':'new','reuse_through_stage':0,'intent':'generate', 'image_count':1,
            'request_context':{'target':{'kind':'current','basis':'current_input'}, 'focus':'current_request'}}
        if mode in {'terminal','continue'} or mode=='missing_then_terminal' and len(calls)==2:
            args['request_context']['image_completion_scope']={'after_images': 'continue' if mode=='continue' else 'terminal',
                'evidence':['做好后比较一下' if mode=='continue' else '做一张新图']}
        elif mode in {'null','invalid_scope'}:
            args['request_context']['image_completion_scope']=None if mode=='null' else {'after_images':'invented'}
        return {'choices':[{'message':{'tool_calls':[{'function':{
            'name':'select_image_workflow','arguments':json.dumps(args,ensure_ascii=False)}}]}}]}
    monkeypatch.setattr('core.config.get_settings',lambda:N(intent_router_enabled=True,dashscope_api_key='offline',
        intent_router_model='offline',intent_router_timeout=5))
    monkeypatch.setattr('services.intent_router.IntentRouter',lambda:N(close=AsyncMock(),call_tool_model=route))
    result=await classify_current_window(text,chat_contract=ChatContract())
    assert result['kind']=='ordinary_image'
    assert len(calls)==(2 if mode.startswith('missing') else 1)
    if mode.startswith('missing'):
        assert 'routing_parameter_correction' in calls[1]['text']
    frame=ImageRequestContext.model_validate(result['request_context'])
    rr.freeze_frame(r,q,frame,result['intent'],image_count=result['image_count'])
    expected='unknown' if mode in {'missing_twice','null','invalid_scope'} else 'continue' if mode=='continue' else 'terminal'
    assert rr.binding(r)['action']['request_context']['image_completion_scope']['after_images']==expected
    # Carry the current window through the real handoff function, instead of
    # preparing a second ideal checkpoint for the completion policy.
    old=copy.deepcopy(cp)
    old['_request_resolution_v1']['action']['request_context']['image_completion_scope']={
        'after_images':'continue','evidence':['旧要求']}
    transferred=payload({'state':source.model_dump(mode='json'),'checkpoint':old,
        'input_message_id':mid,'message':text},cp,task_id=owner,turn_id=str(uuid4()),model_round=1,
        usage={},observation=FollowupObservation(relation='amend',evidence=[text]))
    assert transferred['_request_resolution_v1']==cp['_request_resolution_v1']
    assert transferred['_task_execution']['operations']==source.model_dump(mode='json')['operations']
    assert completion_decision(source,candidate,transferred,task,children,failures)==(
        'finish' if expected=='terminal' else 'resume_model')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['same_input', 'new_input', 'change_action', 'bad_quote'])
async def test_target_correction_preserves_only_current_valid_scope(change):
    from tests.test_request_resolution import setup_case
    from services.agent.image.ecommerce_planner.workflow import WorkflowBinding
    r,p,_,q,rows=setup_case()
    r.checkpoint_base[rr.CONTEXT]['catalog_version']=2
    q=replace(q,content=[TextPart(text='做一张新图')])
    original=ImageRequestContext(target=rr.Target(kind='current',basis='current_input'),focus='current_request',
        image_completion_scope={'after_images':'terminal','evidence':['做一张新图']})
    rr.freeze_frame(r,q,original,'generate',image_count=1)
    # The old workflow projection intentionally has contradictory metadata.
    p.ecom_workflow=N(value=WorkflowBinding(kind='ordinary_image',root_task_id=r.task_id,
        window_task_id=r.task_id,generation_run_id=str(uuid4()),intent='generate',request_context=original),
        save=AsyncMock())
    p.ecom_workflow.value.request_context=original.model_copy(update={
        'image_completion_scope':None})
    target={'kind':'image','basis':'explicit_reference','source_message_id':rows[1]['message_id'],'content_index':1}
    args={'intent':'generate','request_context':{'target':target,'focus':'selected_target'}}
    if change=='new_input':q=replace(q,context_anchor=N(input_message_id=str(uuid4()),base_revision=9))
    if change=='change_action':args['intent']='edit'
    if change=='bad_quote':args['request_context']['image_completion_scope']={'after_images':'terminal','evidence':['别的要求']}
    await rr.select(r,q,p,args,chat_contract=ChatContract())
    scope=rr.binding(r)['action']['request_context']['image_completion_scope']
    assert scope['after_images']==('terminal' if change=='same_input' else 'unknown')
    public=ModelReferenceBoundary(for_runtime(r),chat_contract=ChatContract()).schema(
        rr.selection_schema(r,chat_contract=ChatContract()))['function']['parameters']
    assert 'image_completion_scope' in public['properties']['request_context']['properties']


def test_history_recovery_keeps_original_turn_and_offers_only_current_stage(monkeypatch):
    from tests.test_existing_image_delivery import scenario
    from tests.test_history_display_workflow import workflow
    r,p,_,q,ref,_=scenario(monkeypatch)
    workflow(r,p,q)
    rr.freeze(r,q,{'kind':'ambiguous','basis':'ambiguous'})
    r.checkpoint_base[rr.CONTEXT]['image_results']=[{'source_message_id':ref['message_id'],'content_index':ref['content_index'],
        'original_turn':2,'generated_for_turn':2,'origin_kind':'generated_result','name':'original.png'}]
    # Keep the duplicate upload alias: it must not hide the generated source.
    text=display.recovery_context(r,q,[],chat_contract=ChatContract())
    facts=json.loads(text.split('\n',1)[1]); row=next(i for i in facts['candidates'] if i.get('name')=='original.png')
    assert row['original_turn']==row['generated_for_turn']==2
    assert row['origin_kind']=='generated_result'
    assert sum(i['reference']==row['reference'] for i in facts['candidates'])==1
    native=[content_tools.READ_SCHEMA,content_tools.LIST_IMAGES_SCHEMA,rr.selection_schema(r),
        {'type':'function','function':{'name':'generate_image','parameters':{}}}]
    offered=display.offer(r,q,native,chat_contract=ChatContract())
    wire=ModelReferenceBoundary(for_runtime(r),chat_contract=ChatContract()).model_input([],offered)
    assert {t['function']['name'] for t in wire[1]}=={content_tools.READ,content_tools.LIST_IMAGES,rr.SELECT}
    read=next(t['function'] for t in wire[1] if t['function']['name']==content_tools.READ)
    assert 'show_image' not in read['parameters']['properties']
    Draft202012Validator(read['parameters']).validate({'view_image':row['reference']})
    assert '看旧图填写{"show_image"' not in wire[0][-1]['content']


def test_smart_image_serialization_preserves_public_fields_and_default_is_unchanged():
    from services.handlers.chat.outcome_builder import build_content_parts
    part={'type':'image','url':'https://test.invalid/full.png','image_presentation':'existing_image',
        'thumbnail_url':'https://test.invalid/thumb.webp','preview_url':'https://test.invalid/preview.png',
        'download_url':'https://test.invalid/full.png','asset_id':'asset','task_id':'original-task','name':'old.png',
        'width':1536,'height':1024,'source_message_id':'original','source_content_index':0}
    smart=serialize_content_parts(build_content_parts([part],fallback_text='',chat_contract=ChatContract()))
    assert smart==[part]
    default=serialize_content_parts(build_content_parts([part],fallback_text=''))
    assert default==[{'type':'image','url':part['url'],'width':1536,'height':1024,
        'source_message_id':'original','source_content_index':0}]
    with_private=build_content_parts([{**part,'execution_token':'private'}],fallback_text='',chat_contract=ChatContract())
    assert 'execution_token' not in serialize_content_parts(with_private)[0]


def test_private_contract_capture_is_bounded_lossless_and_opt_in():
    from services.agent.observability.model_request import capture_requests, record_request, retain_contracts
    tools=[{'type':'function','name':'read','description':'x'*70000}]
    rows=[]
    with capture_requests(rows):record_request({'tools':tools},'offline')
    assert rows[0]['schema_omitted'] and 'contract_evidence' not in rows[0]
    rows=[]
    with capture_requests(rows,private_contract=True):record_request({'tools':tools,'tool_choice':'required'},'offline')
    assert json.loads(zlib.decompress(base64.b64decode(rows[0]['contract_evidence']['data'])))==tools
    assert rows[0]['tool_choice']=='required'
    cp={}
    for n in range(12):retain_contracts(cp,rows,input_revision='input',model_round=n)
    saved=cp['_model_contract_evidence_v1']
    assert len(saved['rounds'])==8 and len(saved['contracts'])==1
    assert saved['rounds'][0]['model_round']==4
    retain_contracts(cp,rows,input_revision='new',model_round=0)
    assert len(cp['_model_contract_evidence_v1']['rounds'])==1


def test_private_capture_keeps_only_bounded_host_contracts():
    from services.agent.observability.model_request import capture_requests, record_request
    rows=[]
    host={'intent':'explain','candidates':[{'reference':{'message_id':'source','content_index':0},
        'original_turn':2,'url':'https://private.invalid/image','execution_token':'secret'}],
        'unrelated_private_field':'not-retained'}
    body={'messages':[{'role':'user','content':'private user prose'},
        {'role':'system','content':'[Existing image delivery]\n'+json.dumps(host)}]}
    with capture_requests(rows,private_contract=True):record_request(body,'offline')
    captured=rows[0]['host_contexts']
    assert captured[0]['value']=={'intent':'explain','candidates':[
        {'reference':{'message_id':'source','content_index':0},'original_turn':2}]}
    assert all(s not in json.dumps(captured) for s in ('secret','private.invalid','private user prose','not-retained'))
    body['messages'][1]['content']='[Existing image delivery]\n'+json.dumps({'candidates':[{'name':'x'*17000}]})
    with capture_requests(rows,private_contract=True):record_request(body,'offline')
    assert rows[-1]['host_contexts']['omitted']=='host_context_limit'


def test_entry_policy_does_not_admit_explicit_or_noninteractive_paths():
    from tests.test_final_text_delivery_contract import fresh
    r,p,_,q=fresh()
    assert for_entry(r,q,p) is None
    q=replace(q,params={**q.params,'_is_smart_mode':True})
    assert for_entry(r,q,p) is not None
    assert for_entry(r,replace(q,selected_skill=N(skill_id='ecommerce-main-images')),p) is None
    p.execution_context=replace(p.execution_context,execution_mode='scheduled')
    assert for_entry(r,q,p) is None


def test_other_route_schemas_keep_existing_examples_and_no_new_required_scope():
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    frame=ImageRequestContext.model_json_schema();defs=frame.pop('$defs')
    def tool():return {'type':'function','function':{'name':'select_image_workflow','parameters':{
        'type':'object','properties':{'request_context':copy.deepcopy(frame),'image_count':{'type':['integer','null']}},'$defs':copy.deepcopy(defs)}}}
    a,b=tool(),tool()
    workflow_contract.describe(a);workflow_contract.describe(b,chat_contract=None)
    assert a==b and 'allOf' not in a['function']['parameters']


@pytest.mark.parametrize('frame', [5, 'bad', [], None])
def test_scope_fallback_never_accepts_malformed_business_frame(frame):
    parameters={'type':'object','properties':{'kind':{'type':'string'},'intent':{'type':'string'},
        'request_context':{'type':'object'}}}
    ChatContract().route_schema(parameters)
    arguments={'kind':'ordinary_image','intent':'generate','request_context':frame}
    payload={'choices':[{'message':{'tool_calls':[{'function':{
        'name':'select_image_workflow','arguments':json.dumps(arguments)}}]}}]}
    with pytest.raises(workflow_contract.WorkflowArgumentsError):
        workflow_contract.decode(payload,parameters,unknown_scope_fallback=True)


def test_frontend_wire_fixture_matches_actual_backend_event_and_final_message():
    from pathlib import Path
    from schemas.websocket import build_content_block_add
    from services.handlers.chat.outcome_builder import build_content_parts
    wire=json.loads((Path(__file__).parent/'fixtures/smart_chat_existing_image_wire.json').read_text())
    final=serialize_content_parts(build_content_parts([wire['source_block']],fallback_text='',chat_contract=ChatContract()))
    assert final==wire['final_content']
    event=build_content_block_add('task','conv','assistant',wire['source_block'],delivery_seq=1)
    event.pop('timestamp',None)
    assert event==wire['event']


@pytest.mark.asyncio
@pytest.mark.parametrize('model', ['qwen3.8-flash', 'deepseek-v4-pro'])
async def test_required_recovery_tools_reach_final_provider_transport(model):
    import httpx
    from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
    from tests.test_dashscope_responses import terminal
    requests=[]
    def handle(request):
        requests.append(json.loads(request.content))
        event=terminal() if request.url.path.endswith('responses') else {'choices':[{'delta':{},'finish_reason':'stop'}]}
        return httpx.Response(200,text='data: '+json.dumps(event)+'\n\ndata: [DONE]\n\n')
    adapter=DashScopeChatAdapter(api_key='test',model=model,base_url='https://test.invalid/v1')
    adapter._client=httpx.AsyncClient(base_url='https://test.invalid/v1',transport=httpx.MockTransport(handle))
    try:
        _=[chunk async for chunk in adapter.stream_chat([{'role':'user','content':'最早那张图再发一下'}],
            tools=[content_tools.LIST_IMAGES_SCHEMA],tool_choice='required',enable_builtin_tools=False)]
        assert requests[-1]['tool_choice']=='required'
        assert all(t['type']=='function' for t in requests[-1]['tools'])
    finally:await adapter.close()
