"""Metadata-only repair survives the original fenced SQL checkpoint path."""
import copy
import json
from services.adapters.types import StreamChunk,ToolCallDelta

import pytest
from services.conversation_commands import SafePoint
from services.task_execution import content_objects as co, save_parameter_repair as repair
from services.task_execution.contracts import TaskState
from tests.test_delivery_finish_postgres import (
    seeded,loaded,content_db,dispatch_db,controls_db,followup_db,continuation_db,
    native_result_db,children_db,operation_db,task_db,composition_db,ecom_db,isolated_db,
)
from tests.test_model_directed_loop import case
from tests.test_content_objects import run_content_loop,ref
from tests.test_prompt_items_delivery import delivery_document,TEXTS
from tests.test_save_parameter_repair import chunks,patches


@pytest.mark.parametrize('failure',['after_rejection','before_save_commit','lost_save_reply'])
@pytest.mark.parametrize('continuation',[False,True])
async def test_original_sql_recovery_never_resamples_or_replaces_the_authored_body(content_db,failure,continuation):
    f,_,r,p,h,q,blocks=await seeded(content_db,request_context=True)
    base_count=len(co.catalog(r.task_execution_state));callback=r._replay_checkpoint_callback
    switches={'crashed':False};rounds=0
    full=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    cut=full.index('不改变扣带')+3
    proposals = []
    def continued(runtime):
        from tests.test_save_continuation import continuation_for
        return continuation_for(runtime)
    async def fault(point,payload):
        has_repair=bool(payload.get('_content_response_v1',{}).get(repair.FIELD))
        committed=(payload.get('_content_response_v1',{}).get('phase')=='committed'
                   and len(co.catalog(r.task_execution_state))>base_count)
        reject=point is SafePoint.AFTER_TOOL and has_repair and payload['_content_response_v1']['phase']=='rejected'
        if not switches['crashed'] and ((failure=='after_rejection' and reject) or committed):
            switches['crashed']=True
            if failure!='before_save_commit':await callback(point,payload)
            raise RuntimeError('injected interruption')
        return await callback(point,payload)
    r._replay_checkpoint_callback=fault
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if continuation:
            if rounds==1:
                yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='source',name=co.SAVE,arguments_delta=full[:cut])])
                yield StreamChunk(finish_reason='tool_calls')
                return
            args=continued(r)
            proposals.append(copy.deepcopy(args))
        elif rounds==1:
            args={'document':delivery_document(TEXTS[:2])};args['document']['items'][0]['options']={'aspect_ratio':'invalid'}
        else:args=patches(r)
        for chunk in chunks(args):yield chunk
    with pytest.raises(RuntimeError,match='interruption'):
        await run_content_loop(r,p,h,q,model,blocks=blocks)
    cp=loaded(f)
    state=TaskState.model_validate(cp['_task_execution'])
    assert len(co.catalog(state))==base_count+(failure=='lost_save_reply')
    if failure!='lost_save_reply':
        assert repair.FIELD in cp['_content_response_v1']
        visible = cp['_content_response_v1'][repair.FIELD]['display_text']
        if continuation:
            # A durable proposal can be replayed, but it is not committed
            # text. Both the repair cursor and user-facing block must still
            # be the exact prefix seen before the rejected save.
            journal = cp['_content_response_v1']
            assert journal[repair.FIELD]['raw_arguments'] == full[:cut]
            assert visible == TEXTS[0][:TEXTS[0].index('不改变扣带') + 3]
            preview, = [b for b in cp['content_blocks']
                        if b.get('content_delivery_id') == journal['logical_delivery_id']]
            assert preview['text'] == visible and not preview.get('content_artifact_id')
            if failure == 'before_save_commit':
                assert journal['phase'] == 'proposed'
                pending, = journal['calls']
                assert pending['name'] == co.SAVE
                assert proposals == [json.loads(pending['arguments'])]
            else:
                assert journal['phase'] == 'rejected' and not proposals
        else:
            assert TEXTS[0] in visible
    r2,p2,h2,_=case(callback)
    r2.task_bootstrap=r.task_bootstrap;r2.task_id=r.task_id;r2.conversation_id=r.conversation_id;r2.turn_id=r.turn_id
    r2.task_execution_state=state;r2.committed_task_execution_revision=state.revision
    r2.checkpoint_base=copy.deepcopy(cp)
    p2.execution_context=p.execution_context;p2.messages=copy.deepcopy(cp['messages']);p2.content_controls_available=True
    samples=[]
    async def recover(**kwargs):
        samples.append(True)
        assert failure=='after_rejection','A durable proposed or committed save cannot sample the model'
        for chunk in chunks(continued(r2) if continuation else patches(r2)):yield chunk
    _,restored,_=await run_content_loop(r2,p2,h2,q,recover,blocks=copy.deepcopy(cp['content_blocks']))
    assert len(samples)==(1 if failure=='after_rejection' else 0)
    persisted=loaded(f)
    assert persisted['_content_response_v1']['phase']=='committed'
    rows=co.catalog(r2.task_execution_state)
    assert len(rows)==base_count+1
    row=next(row for row in rows if len(row['items'])==2)
    _,doc,_=co.load(r2.task_execution_state,ref(row))
    assert [it.blocks[0].text for it in doc.items]==TEXTS[:2]
    if not continuation:
        assert doc.items[0].options['aspect_ratio']=='3:4'
        assert doc.items[0].options['resolution']=='2K'
    saved=[b for b in restored if b.get('content_artifact_id')==row['artifact_id']]
    assert len(saved)==1 and saved[0]['text']==co.render(doc)
