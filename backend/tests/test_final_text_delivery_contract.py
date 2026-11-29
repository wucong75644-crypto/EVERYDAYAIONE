"""Final provider tools and hostile/partial endings, not only successful proposals."""
import copy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from services.adapters.types import StreamChunk
from services.handlers.chat import content_tools
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.content_completion import phase, progress
from services.task_execution.content_delivery import KEY
from services.task_execution.contracts import TaskState
from services.task_execution.image_reference_catalog import ImageReferences
from services.task_execution.reference_boundary import ModelReferenceBoundary
from tests.test_content_objects import run_content_loop
from tests.test_plain_authoring_boundary import writing_case
from tests.test_image_reference_catalog import snapshot

FULL = '\n\n'.join(f'## {i}. 灯塔方案{i}\n```prompt\n保留本子外形，封面采用蓝白灯塔与海岸设计{i}。\n```' for i in range(1,4))
PART = FULL.split('\n\n')[0]


def fresh():
    r,p,h,q=writing_case()
    q.params['_ecom_workflow']['image_count']=3
    rr.binding(r)['action']={**q.params['_ecom_workflow']}
    r.task_execution_state=None
    return r,p,h,q


@pytest.mark.asyncio
@pytest.mark.parametrize('first', ['好的', PART])
async def test_no_effect_state_and_short_group_must_recover_before_final(first):
    r,p,h,q=fresh();rounds=[]
    async def model(**kwargs):
        rounds.append(kwargs)
        if len(rounds)==1:
            yield StreamChunk(content=first)
        else:
            assert phase(r,q)['stage']=='author_required'
            assert progress(r,q)['delivered_items']==(1 if first==PART else 0)
            # A process restore must retain the same scope, partial artifact and retry allowance.
            r.checkpoint_base=json.loads(json.dumps(r.checkpoint_base))
            if r.task_execution_state:
                r.task_execution_state=TaskState.model_validate_json(r.task_execution_state.model_dump_json())
            assert progress(r,q)['complete'] is False
            yield StreamChunk(content=FULL)
        yield StreamChunk(finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(rounds)==2 and progress(r,q)=={'expected_items':3,'delivered_items':3,'complete':True}
    assert phase(r,q) is None and blocks[-1]['content_delivery_final'] is True
    assert not any(b.get('content_incomplete') for b in blocks)
    assert any(len(g['items'])==3 for g in co.catalog(r.task_execution_state))
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_ack_is_bounded_and_cannot_mark_delivery_complete():
    r,p,h,q=fresh();calls=[]
    async def model(**kwargs):
        calls.append(kwargs);yield StreamChunk(content='好的');yield StreamChunk(finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(calls)==2 and not co.catalog(r.task_execution_state)
    assert blocks[-1]['content_incomplete'] and blocks[-1]['task_status']=='partial'
    assert progress(r,q)['complete'] is False
    assert r.checkpoint_base[KEY]['control_rejections']==2


@pytest.mark.asyncio
async def test_bad_save_then_ack_then_full_body_uses_actual_contract():
    from services.adapters.types import ToolCallDelta
    r,p,h,q=fresh();calls=[]
    async def model(**kwargs):
        calls.append(kwargs)
        save=next(t['function'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
        assert set(save['parameters']['properties'])=={'document','delivery_complete'}
        examples=save['parameters']['examples']
        assert json.dumps(examples,ensure_ascii=False) in save['description']
        assert 'confirmation' not in save['description'] and 'continue_execution' not in save['description']
        if len(calls)==1:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='bad-save',name=co.SAVE,
                arguments_delta=json.dumps({'document':{'title':'灯塔','items':[{'title':'第一套','body':'完整灯塔正文'}]},'confirmation':{}}))],finish_reason='tool_calls')
        else:
            yield StreamChunk(content='好的' if len(calls)==2 else FULL)
            yield StreamChunk(finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(calls)==3 and progress(r,q)['complete']
    assert any(b.get('type')=='tool_step' and b.get('status')=='error' for b in blocks)
    assert blocks[-1]['content_delivery_final']


@pytest.mark.parametrize('reference', [False,True])
@pytest.mark.parametrize('catalog', [False,True])
def test_published_prose_examples_repair_and_second_projection_agree(reference,catalog):
    source={'type':'function','function':{'name':co.SAVE,'description':'source',
        'parameters':co.save_parameters(require_presentation=reference)}}
    p=SimpleNamespace(plain_image_text_delivery=not reference,reference_text_delivery=reference)
    tool=content_tools.text_authoring_tools([source],p)[0]
    boundary=ModelReferenceBoundary(ImageReferences(snapshot()) if catalog else None)
    first=boundary.schema(tool);again=boundary.schema(first)
    assert first==again
    f=first['function']
    assert not any(key.startswith('_') for key in f)
    assert set(f['parameters']['properties'])=={'document','delivery_complete'}
    assert 'continue_execution' not in f['description'] and 'confirmation' not in f['description']
    if reference and catalog:
        assert '条目prompt包含positive与negative' in f['description']
        assert 'body写完整正文' not in f['description']
    assert json.dumps(f['parameters']['examples'],ensure_ascii=False) in f['description']
    for example in f['parameters']['examples']:
        Draft202012Validator(f['parameters']).validate(example)
    from services.task_execution.reference_prompt_format import FormatArgumentsError
    rejection=boundary.repair(FormatArgumentsError([{'path':'$.bad','reason':'未知字段'}]),f)
    assert rejection['parameters']==f['parameters']
    assert rejection['message'].startswith(f['description'])


@pytest.mark.asyncio
async def test_complete_registration_is_not_recounted_under_a_new_input():
    from dataclasses import replace
    r,p,h,q=fresh()
    async def model(**kwargs):yield StreamChunk(content=FULL);yield StreamChunk(finish_reason='stop')
    await run_content_loop(r,p,h,q,model)
    assert progress(r,q)['complete']
    other=replace(q,context_anchor=SimpleNamespace(input_message_id=str(uuid4()),base_revision=99))
    assert progress(r,other)['delivered_items']==0 and not progress(r,other)['complete']


@pytest.mark.asyncio
async def test_fragmented_explicit_delivery_accumulates_only_current_input():
    from services.adapters.types import ToolCallDelta
    r,p,h,q=fresh();calls=[]
    async def model(**kwargs):
        calls.append(kwargs)
        n=len(calls)
        if n==2:
            assert progress(r,q)['delivered_items']==1 and not progress(r,q)['complete']
        items=[{'title':f'第{i}套','body':f'保持本子结构，蓝白灯塔正文{i}'} for i in ([1] if n==1 else [2,3])]
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id=f'fragment-{n}',name=co.SAVE,
            arguments_delta=json.dumps({'document':{'title':'分段方案','items':items},'delivery_complete':n==2}))])
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(calls)==2 and progress(r,q)['complete']
    assert len(r.checkpoint_base[KEY]['artifact_ids'])==2
    assert [b.get('content_delivery_final') for b in blocks if b.get('content_artifact_id')]==[False,True]


@pytest.mark.asyncio
async def test_selection_preserves_same_request_count_and_explicit_correction_uses_one_source():
    from unittest.mock import AsyncMock
    from services.agent.image.ecommerce_planner.workflow import WorkflowBinding,ImageRequestContext
    from services.task_execution.request_window import projection
    r,p,h,q=fresh()
    f=ImageRequestContext(target=rr.Target(kind='current',basis='current_input'),focus='current_request')
    p.ecom_workflow=SimpleNamespace(value=WorkflowBinding(kind='ordinary_image',root_task_id=str(r.task_id),
        window_task_id=str(r.task_id),generation_run_id=str(uuid4()),intent='write',image_count=3,request_context=f),save=AsyncMock())
    args={'intent':'write','request_context':{'target':{'kind':'current','basis':'current_input'},'focus':'current_request'}}
    await rr.select(r,q,p,args)
    assert rr.binding(r)['action']['image_count']==3
    assert p.ecom_workflow.value.image_count==projection(r,q)['image_count']==3
    await rr.select(r,q,p,{**args,'image_count':2})
    assert rr.binding(r)['action']['image_count']==2
    assert p.ecom_workflow.value.image_count==projection(r,q)['image_count']==2
    assert progress(r,q)['expected_items']==2
    image=rr.context(r)['requests'][1]['images'][0]['reference']
    await rr.select(r,q,p,{'intent':'write','request_context':{'target':{
        'kind':'image','basis':'explicit_reference','source_message_id':image['message_id'],
        'content_index':image['content_index']},'focus':'current_request'}})
    assert projection(r,q)['image_count']==2
    from dataclasses import replace
    changed=replace(q,context_anchor=SimpleNamespace(input_message_id=q.context_anchor.input_message_id,base_revision=99))
    await rr.select(r,changed,p,args)
    assert projection(r,changed)['image_count'] is None  # A stale input cannot donate its quantity.


@pytest.mark.asyncio
async def test_short_registered_group_then_repeated_ack_keeps_logical_task_partial():
    r,p,h,q=fresh();calls=[]
    async def model(**kwargs):
        calls.append(kwargs)
        yield StreamChunk(content=PART if len(calls)==1 else '收到')
        yield StreamChunk(finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(calls)==2
    assert progress(r,q)['delivered_items']==1 and not progress(r,q)['complete']
    assert r.task_execution_state.status=='partial'
    assert blocks[-1]['content_incomplete']


@pytest.mark.asyncio
async def test_private_draft_is_not_visible_text_but_can_feed_an_explicit_file_delivery():
    r,p,h,q=fresh()
    async def model(**kwargs):yield StreamChunk(content=FULL);yield StreamChunk(finish_reason='stop')
    await run_content_loop(r,p,h,q,model)
    r.checkpoint_base[KEY]['projected']=False
    assert not progress(r,q)['complete']
    rr.binding(r)['action']['request_context']['deliveries']=['code_execute']
    assert progress(r,q)['complete']


def test_invalid_full_control_example_cannot_be_published_as_model_guidance():
    from services.task_execution.model_tool_contract import publish
    with pytest.raises(ValueError, match='MODEL_TOOL_EXAMPLE_CONTRACT_MISMATCH'):
        publish({'name':'resolve_request_target','description':'explanation',
            'parameters':{'type':'object','additionalProperties':False,'properties':{'intent':{'type':'string'}},
                'required':['intent'],'examples':[{'intent':'write','materials':'[]'}]}})


@pytest.mark.asyncio
async def test_corrected_partial_group_does_not_count_the_same_first_item_twice():
    r,p,h,q=fresh();calls=[]
    async def model(**kwargs):
        calls.append(kwargs)
        yield StreamChunk(content=PART if len(calls)==1 else '\n\n'.join(FULL.split('\n\n')[:2]))
        yield StreamChunk(finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(calls)==2 and progress(r,q)['delivered_items']==2
    assert not progress(r,q)['complete'] and blocks[-1]['content_incomplete']
