"""Ordinary-chat opt-in, complete wire contracts and customer failure paths."""
import copy
import json
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from services.adapters.types import StreamChunk
from services.agent.image.ecommerce_planner.workflow import WorkflowBinding
from services.handlers.chat import content_tools
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.smart_chat_contract import ChatContract, resolve_scope
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.content_completion import progress
from services.task_execution.content_delivery import input_revision
from services.task_execution.image_reference_catalog import ImageReferences
from services.task_execution.reference_boundary import ModelReferenceBoundary, NativeContext
from tests.test_content_objects import run_content_loop
from tests.test_final_text_delivery_contract import fresh, FULL, PART
from tests.test_image_reference_catalog import snapshot


def opt_in(r, p, q, *, kind='ordinary_image'):
    p.ecom_workflow = SimpleNamespace(value=WorkflowBinding(kind=kind, mode='new',
        root_task_id=str(r.task_id), window_task_id=str(r.task_id), generation_run_id=str(uuid4()),
        input_revision=input_revision(r, q), intent=content_tools.semantic_intent(q, r)),
        server_selected=lambda: False, coordinate=AsyncMock(), needs_planner=AsyncMock(return_value=False),
        context_message=lambda: None, barrier=AsyncMock(return_value=None))


@pytest.mark.parametrize('case', ['ordinary', 'unbound_ecommerce', 'unknown', 'stale_workflow',
    'stale_selection', 'review', 'no_workflow', 'no_context'])
def test_positive_scope_never_admits_other_entries(case):
    r,p,_,q=fresh();opt_in(r,p,q)
    if case=='unbound_ecommerce': p.ecom_workflow.value.kind='main_images'
    elif case=='unknown': p.ecom_workflow.value.kind='needs_input'
    elif case=='stale_workflow': p.ecom_workflow.value.input_revision='old'
    elif case=='stale_selection': rr.binding(r)['input_revision']='old'
    elif case=='no_workflow': p.ecom_workflow=None
    elif case=='no_context': p.execution_context=None
    assert (resolve_scope(r,q,p,task_review=case=='review') is not None)==(case=='ordinary')


@pytest.mark.parametrize('reference', [False,True])
def test_invalid_required_case_is_rejected_only_in_opted_in_compiler(reference):
    source={'type':'function','function':{'name':co.SAVE,'description':'source',
        'parameters':co.save_parameters(require_presentation=reference)}}
    tool=content_tools.text_authoring_tools([source],SimpleNamespace(
        plain_image_text_delivery=not reference,reference_text_delivery=reference))[0]
    tool['function']['parameters']['examples'].append({'invalid_case':True})
    original=copy.deepcopy(tool)
    frozen=snapshot()
    ordinary=ModelReferenceBoundary(ImageReferences(frozen),chat_contract=ChatContract())
    with pytest.raises(ValueError,match='MODEL_TOOL_EXAMPLE_CONTRACT_MISMATCH'):
        ordinary.schema(tool)
    default=ModelReferenceBoundary(ImageReferences(frozen)).schema(tool)
    assert default==ModelReferenceBoundary(ImageReferences(frozen),chat_contract=None).schema(tool)
    assert not any('invalid_case' in x for x in default['function']['parameters']['examples'])
    assert tool==original


def test_read_receipt_projection_preserves_original_and_nonchat_messages():
    receipt={'format_contract':{'profile_id':'reference-prompts-v1','rendered_limits':{'prompt':20000}},
        'item':copy.deepcopy(co.creation_examples(True)[0]['document']['items'][0])}
    messages=[{'role':'tool','tool_call_id':'read','content':json.dumps(receipt,ensure_ascii=False)}]
    original=copy.deepcopy(messages)
    catalog=ImageReferences(snapshot())
    old,_=ModelReferenceBoundary(catalog).model_input(messages,[])
    new,_=ModelReferenceBoundary(catalog,chat_contract=ChatContract()).model_input(messages,[])
    default_receipt=json.loads(old[0]['content']);chat_receipt=json.loads(new[0]['content'])
    assert 'continue_execution' in default_receipt['format_contract']['model_input_guidance']
    assert 'model_input_guidance' not in chat_receipt['format_contract']
    expected=copy.deepcopy(default_receipt);expected['format_contract'].pop('model_input_guidance')
    assert chat_receipt==expected and messages==original
    assert old==ModelReferenceBoundary(catalog).model_input(messages,[])[0]
    assert ChatContract().receipt({'body':{'format_contract':{'model_input_guidance':'用户原文'}}})=={
        'body':{'format_contract':{'model_input_guidance':'用户原文'}}}


def test_repairs_use_exact_offered_contract_and_keep_error_evidence():
    offered={'name':co.SAVE,'description':'只允许修订', 'parameters':{'type':'object',
        'properties':{'base':{'type':'object'},'updates':{'type':'array'}},'required':['base','updates']}}
    error={'ok':False,'accepted':False,'code':'CONTENT_PRESENTATION_ARGUMENTS_INVALID',
        'submission_state':'not_dispatched','issues':[{'path':'$.updates[0].item.body','reason':'错误'}],
        'recovery':{'action':'repair_arguments'}}
    result=ChatContract().repair(error,offered)
    assert result['parameters']==offered['parameters']
    assert result['issues'][0]['path']=='$.updates[0].body'
    assert result['submission_state']=='not_dispatched' and not result['accepted']
    assert result['recovery']==error['recovery']
    assert ChatContract().repair(error,None)['recovery']['action']=='retain_draft'


def test_old_format_rejection_cannot_reintroduce_execution_fields():
    native={'code':'CONTENT_PRESENTATION_INCOMPLETE','ok':False,'issues':[
        {'path':'$.document.display_prefix','reason':'缺少章节'}]}
    refs=ImageReferences(snapshot());text=json.dumps(native)
    default=json.loads(refs.text(text))
    chat=json.loads(refs.text(text,chat_contract=ChatContract()))
    assert 'continue_execution' in default['message']
    assert 'continue_execution' not in chat['message'] and 'confirmation' not in chat['message']
    assert chat['issues']==default['issues'] and chat['code']==native['code']


@pytest.mark.asyncio
@pytest.mark.parametrize('first',['好的',PART])
async def test_customer_three_schemes_recovers_from_ack_or_only_one_without_execution(first):
    r,p,h,q=fresh();opt_in(r,p,q);rounds=[]
    async def model(**kwargs):
        rounds.append(kwargs)
        assert resolve_scope(r,q,p) is not None
        offered=next(t['function'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
        assert set(offered['parameters']['properties'])=={'document','delivery_complete'}
        assert 'continue_execution' not in offered['description']
        for example in offered['parameters']['examples']:
            Draft202012Validator(offered['parameters']).validate(example)
        yield StreamChunk(content=first if len(rounds)==1 else FULL,finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(rounds)==2 and progress(r,q)['complete']
    assert blocks[-1]['content_delivery_final'] and not blocks[-1].get('content_incomplete')
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_customer_repeated_ack_stops_partial_and_survives_restore():
    r,p,h,q=fresh();opt_in(r,p,q);rounds=[]
    async def model(**kwargs):
        rounds.append(kwargs)
        r.checkpoint_base=json.loads(json.dumps(r.checkpoint_base))
        yield StreamChunk(content='好的',finish_reason='stop')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert len(rounds)==2 and blocks[-1]['task_status']=='partial'
    assert '完整交付' in blocks[-1]['text'] and not progress(r,q)['complete']
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_plain_scheme_chunks_are_visible_before_provider_finishes():
    r,p,h,q=fresh();opt_in(r,p,q);sink=CollectingExecutionSink()
    async def model(**kwargs):
        yield StreamChunk(content=FULL[:15])
        assert sink.text==FULL[:15]
        yield StreamChunk(content=FULL[15:])
        assert sink.text==FULL
        yield StreamChunk(finish_reason='stop')
    await run_content_loop(r,p,h,q,model,sink=sink)
    assert progress(r,q)['complete']


@pytest.mark.asyncio
@pytest.mark.parametrize('reference',[False,True])
async def test_customer_old_scheme_read_stop_then_revision_uses_chat_contract(monkeypatch,reference):
    from tests import test_content_completion_workflow as customer
    original=customer.revision_case
    async def scoped_case(*args,**kwargs):
        r,p,h,q,row=await original(*args,**kwargs)
        opt_in(r,p,q)
        return r,p,h,q,row
    monkeypatch.setattr(customer,'revision_case',scoped_case)
    await customer.test_actual_read_then_model_stop_then_save_advances_same_main_loop(monkeypatch,reference)


@pytest.mark.asyncio
async def test_customer_find_old_image_promises_then_really_displays_under_chat_scope(monkeypatch):
    from tests import test_history_display_workflow as customer
    from services.adapters.types import ToolCallDelta
    from services.handlers.chat import existing_image_delivery as display
    from services.handlers.chat import content_tools as ct
    from services.task_execution.image_reference_catalog import for_runtime
    from tests.test_existing_image_delivery import scenario
    r,p,h,q,ref,image=scenario(monkeypatch)
    rr.freeze(r,q,{'kind':'ambiguous','basis':'ambiguous'})
    workflow=customer.workflow(r,p,q)
    workflow.value.input_revision=input_revision(r,q)
    rounds=[]
    async def stream(**kwargs):
        rounds.append(kwargs)
        if len(rounds)==1:
            yield StreamChunk(content='我核实后再发给你。')
        else:
            assert kwargs['tool_choice']=='required' and kwargs['enable_builtin_tools'] is False
            assert {t['function']['name'] for t in kwargs['tools']} <= {
                ct.READ,ct.LIST_IMAGES,rr.SELECT,rr.RESPOND}
            args=for_runtime(r).encode(display.selection_arguments(ref))
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='choose',name=rr.SELECT,arguments_delta=json.dumps(args))])
    _,blocks,totals=await run_content_loop(r,p,h,q,stream)
    assert len(rounds)==2 and display.complete(r,q,blocks)
    assert [b for b in blocks if b.get('type')=='image']==[image]
    assert '我核实后再发给你' not in totals.text
    assert not any(m.get('role')=='assistant' and m.get('content')=='我核实后再发给你。' for m in p.messages)
    failed=[json.loads(m['content']) for m in p.messages if m.get('role')=='system'
            and str(m.get('content','')).startswith('{"unpublished_attempt"')]
    assert failed[0]['delivered'] is False and failed[0]['unpublished_attempt']=='我核实后再发给你。'


@pytest.mark.asyncio
async def test_saved_revision_cannot_finish_by_claiming_submission_in_chat_scope(monkeypatch):
    from tests import test_content_completion_workflow as customer
    from tests.test_saved_revision_workflow import tools_for
    original=customer.customer_case
    async def scoped_case(*args,**kwargs):
        r,p,h,q,row=await original(*args,**kwargs)
        opt_in(r,p,q)
        return r,p,h,q,row
    monkeypatch.setattr(customer,'customer_case',scoped_case)
    dispatch=customer.execute
    async def with_offered_contract(r,p,h,q,calls,*args,**kwargs):
        p.model_visible_tools=tools_for(r,q)
        return await dispatch(r,p,h,q,calls,*args,**kwargs)
    monkeypatch.setattr(customer,'execute',with_offered_contract)
    await customer.test_saved_revision_still_needs_actual_image_submission_after_model_stops(monkeypatch)


@pytest.mark.asyncio
async def test_invalid_save_then_ack_then_full_text_recovers_with_chat_contract(monkeypatch):
    from tests import test_final_text_delivery_contract as customer
    original=customer.fresh
    def scoped_case():
        r,p,h,q=original();opt_in(r,p,q)
        return r,p,h,q
    monkeypatch.setattr(customer,'fresh',scoped_case)
    await customer.test_bad_save_then_ack_then_full_body_uses_actual_contract()


def test_scoped_edit_contract_restores_the_selected_old_image_and_keeps_instruction():
    from services.tools import build_legacy_catalog
    from services.task_execution import inline_image_action
    refs=ImageReferences(snapshot())
    source=build_legacy_catalog().require('generate_image').to_schema()
    tools=content_tools.model_tools([source],inline_image=True,generated_image_edit=True)
    public=ModelReferenceBoundary(refs,chat_contract=ChatContract()).schema(tools)[0]['function']
    handle=next(iter(refs.references))
    args={'image_ref':handle,'edit_instruction':'就用刚找回的图，把桌布换成浅蓝色，封面别动。'}
    Draft202012Validator(public['parameters']).validate(args)
    native=refs.decode_call('generate_image',args)
    item=inline_image_action.SingleImageEdit.model_validate(native).content_item()
    assert item.body==args['edit_instruction']
    assert item.materials[0].reference.message_id==refs.references[handle]['message_id']


def test_model_narrative_is_held_only_until_required_receipts_and_selections():
    from services.handlers.chat.smart_chat_delivery import hold_narrative
    facts=dict(route_pending=False,draft_pending=None,display_pending=False,image_reply=False,
        verified_image_receipt=False,missing_delivery={},video_pending=False)
    assert not hold_narrative(**facts)  # Plain writing is immediately streamable.
    assert hold_narrative(**{**facts,'image_reply':True})
    assert not hold_narrative(**{**facts,'image_reply':True,'verified_image_receipt':True})
    for key,value in [('route_pending',True),('display_pending',True),
                      ('draft_pending',{'stage':'revision_required'}),('missing_delivery',{'file':'file'})]:
        assert hold_narrative(**{**facts,key:value})


@pytest.mark.asyncio
@pytest.mark.parametrize('raw',['{"document":{"items":[}', '{"document":{},"document":{}}'])
async def test_malformed_json_uses_actual_contract_even_after_batch_repair(raw):
    from tests.test_model_directed_loop import execute
    r,p,h,q=fresh();opt_in(r,p,q);p.content_controls_available=True
    source={'type':'function','function':{'name':co.SAVE,'description':'source',
        'parameters':co.save_parameters()}}
    authoring=content_tools.text_authoring_tools([source],SimpleNamespace(
        plain_image_text_delivery=True,reference_text_delivery=False))
    wire=ModelReferenceBoundary(ImageReferences(snapshot()),chat_contract=ChatContract()).schema(authoring)[0]['function']
    p.model_visible_tools={co.SAVE:wire}
    p.content_visible_tools={co.SAVE:source['function']}
    await execute(r,p,h,q,[{'name':co.SAVE,'id':'malformed','arguments':raw}])
    result=json.loads(next(m['content'] for m in reversed(p.messages) if m.get('tool_call_id')=='malformed'))
    assert result['parameters']==wire['parameters']
    assert 'continue_execution' not in result['message'] and 'new_content' not in result['message']
    assert result['submission_state']=='not_dispatched' and result['issues']
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_actual_contract_cannot_fall_back_to_a_wider_save_form():
    from tests.test_model_directed_loop import execute
    r,p,h,q=fresh();opt_in(r,p,q);p.content_controls_available=True
    p.model_visible_tools={};p.content_visible_tools={co.SAVE:co.SCHEMA['function']}
    args={'document':{'title':'新稿','items':[{'title':'第一套','body':'正文'}]}}
    await execute(r,p,h,q,[{'name':co.SAVE,'id':'missing-contract','arguments':json.dumps(args)}])
    result=json.loads(next(m['content'] for m in reversed(p.messages) if m.get('tool_call_id')=='missing-contract'))
    assert result['code']=='MODEL_TOOL_CONTRACT_UNAVAILABLE'
    assert result['recovery']['action']=='retain_draft' and 'parameters' not in result
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('adopted',[False,True])
@pytest.mark.parametrize('reference',[False,True])
async def test_false_revision_claims_stop_partial_with_original_draft_intact(monkeypatch,reference,adopted):
    from tests import test_content_completion_workflow as customer
    original=customer.revision_case
    async def scoped_case(*args,**kwargs):
        r,p,h,q,row=await original(*args,**kwargs);opt_in(r,p,q)
        return r,p,h,q,row
    monkeypatch.setattr(customer,'revision_case',scoped_case)
    await customer.test_bare_false_saved_claim_is_held_and_bounded_without_adoption(reference,adopted)
