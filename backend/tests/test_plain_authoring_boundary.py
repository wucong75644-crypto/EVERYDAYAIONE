"""Fresh writing in an old conversation stays text delivery, not image execution."""
import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from schemas.message import TextPart
from services.handlers.chat import content_tools
from services.task_execution import request_resolution as rr
from tests.test_request_resolution import setup_case
from tests.semantic_fixtures import semantic_request


def writing_case(*, intent='write', target='current', confirmation=None):
    r,p,h,q,rows=setup_case()
    frame={'confirmation':confirmation} if confirmation else {}
    q=semantic_request(replace(q,content=[TextPart(text='帮我想三个蓝白灯塔封面方案，本子的样子别改。先看方案，不出图。')]),intent,**frame)
    rr.freeze(r,q,{'kind':target,'basis':'current_input' if target=='current' else 'ambiguous'})
    return r,p,h,q


def test_old_catalog_does_not_disable_new_independent_text_delivery():
    r,_,_,q=writing_case()
    assert content_tools.prefers_plain_image_text(q,r,saved_source_available=True)


def test_new_waiting_conditions_keep_the_structured_confirmation_contract():
    r,_,_,q=writing_case(confirmation={'tool':'generate_image','wait_all':True})
    assert not content_tools.prefers_plain_image_text(q,r)


@pytest.mark.asyncio
@pytest.mark.parametrize('pending', [True,False])
async def test_screenshot_flags_are_rejected_by_phase_before_execution_format_validation(pending):
    from services.task_execution import content_objects as co
    from tests.test_model_directed_loop import execute
    from tests.test_task_execution_model_bridge import call
    r,p,h,q=writing_case(intent='write_then_submit_images' if pending else 'write',target='ambiguous' if pending else 'current')
    p.content_controls_available=True
    p.plain_image_text_delivery=not pending
    offered = content_tools.text_authoring_tools([co.SCHEMA], p)[0]['function']
    p.model_visible_tools={co.SAVE:offered}
    before=copy.deepcopy(r.task_execution_state)
    args={'document':{'title':'三套新方案','items':[{'title':'方案一','body':'保留本子结构。'}]},
        'new_content':True,'continue_execution':False}
    await execute(r,p,h,q,[call(co.SAVE,args,'wrong-mode')])
    result=json.loads(p.messages[-1]['content'])
    assert result['code']==('REQUEST_TARGET_UNRESOLVED' if pending else co.INVALID_OBJECT)
    if pending:
        assert 'parameters' not in result
    else:
        assert set(result['parameters']['properties']) == {'document', 'delivery_complete'}
        assert all(issue['reason'] != '值不符合const' for issue in result['issues'])
    assert r.task_execution_state==before
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_fresh_text_is_streamed_and_registered_without_model_save_in_old_conversation():
    from services.adapters.types import StreamChunk
    from services.task_execution import content_objects as co
    from tests.test_content_objects import registered,run_content_loop
    r,p,h,q,old=await registered()
    from uuid import uuid4
    new_input=str(uuid4())
    r.checkpoint_base[rr.CONTEXT]={'version':1,'input_message_id':new_input,'requests':[
        {'message_id':new_input,'root_task_id':str(r.task_id),
         'source_sha256':'a'*64,'text_excerpt':'再写三套新方案','images':[],'has_execution_state':True}]}
    q=semantic_request(replace(q,content=[TextPart(text='再写三套新方案，先不出图。')],
        context_anchor=SimpleNamespace(input_message_id=new_input,base_revision=40)),'write')
    rr.freeze(r,q,{'kind':'current','basis':'current_input'})
    original=copy.deepcopy(co.load(r.task_execution_state,{'artifact_id':old['artifact_id'],'item_index':1})[1])
    chunks=['## 1. 新晨雾\n```prompt\n本子不变，封面晨雾灯塔。\n```\n\n',
            '## 2. 新夜航\n```prompt\n本子不变，封面夜航灯塔。\n```\n\n',
            '## 3. 新海岸\n```prompt\n本子不变，封面海岸灯塔。\n```']
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    sink=CollectingExecutionSink()
    requests=[]
    async def model(**kwargs):
        requests.append(kwargs)
        save = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert set(save['parameters']['properties']) == {'document', 'delivery_complete'}
        assert 'generate_image' not in {t['function']['name'] for t in kwargs['tools']}
        streamed=''
        for chunk in chunks:
            yield StreamChunk(content=chunk)
            streamed+=chunk
            assert sink.text==streamed  # Emitted before generation/registration finishes.
        yield StreamChunk(finish_reason='stop')
    sink,blocks,_=await run_content_loop(r,p,h,q,model,sink=sink)
    assert len(requests)==1
    assert ''.join(chunks) in sink.text
    assert co.load(r.task_execution_state,{'artifact_id':old['artifact_id'],'item_index':1})[1]==original
    current=[g for g in co.catalog(r.task_execution_state) if g['artifact_id']!=old['artifact_id']]
    assert len(current)==1 and len(current[0]['items'])==3
    assert not any(b.get('tool_name')==co.SAVE for b in blocks)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('reference', [False, True])
def test_text_authoring_json_examples_match_the_offered_contract(reference):
    from jsonschema import Draft202012Validator
    from services.task_execution import content_objects as co
    source={'type':'function','function':{'name':co.SAVE,'description':'original',
        'parameters':co.save_parameters(require_presentation=reference)}}
    p=SimpleNamespace(plain_image_text_delivery=not reference,reference_text_delivery=reference)
    public=content_tools.text_authoring_tools([source],p)[0]['function']
    params=public['parameters']
    assert set(params['properties'])=={'document','delivery_complete'}
    assert source['function']['parameters']['properties'].get('continue_execution')
    assert set(params['$defs']['Material']['required'])=={'reference','role','usage'}
    for example in params['examples']:
        Draft202012Validator(params).validate(example)
        assert set(example)=={'document'}
        assert json.dumps(params['examples'],ensure_ascii=False) in public['description']
