import copy,json
import pytest
from jsonschema import Draft202012Validator
from services.adapters.types import StreamChunk,ToolCallDelta
from services.adapters.dashscope.chat_adapter import DashScopeStreamProtocolError
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co,save_parameter_repair as repair
from tests.test_prompt_items_delivery import prompt_case,delivery_document,TEXTS
from tests.test_content_objects import run_content_loop,ref

def continuation_for(runtime,request=None):
    state=repair.read(runtime,request)
    document=delivery_document(TEXTS[:2])
    prefix=state['arguments']['document']['items'][0]['blocks'][0]['text']
    return {'continuation':{'proposal_ref':state['proposal_ref'],'patches':[
        {'op':'append','path':'/document/items/0/blocks/0/text','value':TEXTS[0][len(prefix):]},
        {'op':'append','path':'/document/items','value':[document['items'][1]]}]}}


@pytest.mark.parametrize('ending',['tool_calls','length','protocol_error','gateway_protocol_error',None,'stop'])
async def test_incomplete_new_draft_only_appends_missing_arguments_and_commits_same_visible_prefix(ending):
    r,p,h,q=await prompt_case();full=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    cut=full.index('不改变扣带')+3;prefix=full[:cut];rounds=0;events=[]
    class Sink(CollectingExecutionSink):
        async def on_block(self,b):
            await super().on_block(b)
            visible=next((row for row in self.blocks if row.get('content_delivery_id')==b.get('content_delivery_id')),b)
            events.append(copy.deepcopy(visible))
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:raw=prefix
        else:
            assert rounds==2
            state=repair.read(r,q);assert state['kind']=='continuation'
            from services.task_execution.content_action import evaluate
            assert evaluate(r,q).completion['stage']=='save_repair_required'
            from services.skills.context import model_messages
            context=model_messages([],kwargs['tools'],[],[])[0]['content']
            assert '不用拼JSON续串' in context
            assert 'delivery_complete' not in context
            actions=[m['content'] for m in kwargs['messages'] if m.get('role')=='system'
                and isinstance(m.get('content'),str) and m['content'].startswith('[Current saved draft action]')]
            assert actions and all('save_repair_required' in m and '用document保存整组' not in m for m in actions)
            raw=json.dumps(continuation_for(r,q),ensure_ascii=False)
            schema=next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
            Draft202012Validator(schema).validate(json.loads(raw))
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='draft',name=co.SAVE,arguments_delta=raw)])
        if rounds==1 and ending=='gateway_protocol_error':
            from services.model_gateway_retry import ModelGatewayError
            raise ModelGatewayError(None,DashScopeStreamProtocolError('missing terminal'))
        if rounds==1 and ending=='protocol_error':raise DashScopeStreamProtocolError('missing terminal')
        yield StreamChunk(finish_reason=ending if rounds==1 else 'tool_calls')
    sink,blocks,_=await run_content_loop(r,p,h,q,model,sink=Sink())
    assert rounds==2
    responses=r.checkpoint_base['_model_responses_v1']
    assert not responses[0]['calls'][0]['json_valid'] and responses[-1]['calls'][0]['json_valid']
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert [it.blocks[0].text for it in doc.items]==TEXTS[:2]
    visible=[b for b in events if b.get('content_delivery_id') and ':save-status:' not in b['content_delivery_id']]
    assert visible[-1].get('content_artifact_id')
    assert all(b['text'].startswith(a['text']) for a,b in zip(visible,visible[1:]))
    assert len({b['content_delivery_id'] for b in visible})==1
    assert sink.text==co.render(doc) and repair.read(r,q) is None
    calls=[c['function']['arguments'] for m in p.messages for c in m.get('tool_calls',[]) if c['function']['name']==co.SAVE]
    assert 'continuation' in json.loads(calls[-1])
    assert calls[0]==prefix
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('field',['continue_execution','new_content'])
async def test_continuation_cannot_expand_the_original_offered_authorization(field):
    r,p,h,q=await prompt_case();full=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    cut=full.index('不改变扣带')+3;rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:raw=full[:cut]
        else:
            wire=continuation_for(r,q)
            if rounds==2:wire['continuation']['patches'].append({'op':'set','path':'/'+field,'value':True})
            raw=json.dumps(wire,ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='draft',name=co.SAVE,arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert rounds==3
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert [it.blocks[0].text for it in doc.items]==TEXTS[:2]
    errors=[json.loads(m['content']) for m in p.messages if m.get('role')=='tool']
    assert sum(x.get('ok') is False for x in errors)==2
    h._execute_tool_calls.assert_not_awaited()


async def test_truncated_metadata_does_not_authorize_appending_to_a_finished_body():
    r,p,h,q=await prompt_case();rounds=0
    document=delivery_document(TEXTS[:1]);document['items'][0]['materials']=[{'title':'','text':''}]
    raw=json.dumps({'document':document},ensure_ascii=False)
    raw=raw[:-3] # Cut the final item title's string and outer containers, as in the incident.
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:wire=raw
        else:
            record=repair.read(r,q)
            assert not any(path.endswith('/text') for path in record['append_paths'])
            receipt=repair.feedback(r,q,{})
            assert any('materials' in issue['path'] for issue in receipt['recovered_issues'])
            wire=json.dumps({'continuation':{'proposal_ref':record['proposal_ref'],'patches':[
                {'op':'set','path':'/document/items/0/materials','value':[]},
                {'op':'append','path':'/document/items','value':[delivery_document(TEXTS[:2])['items'][1]]}]}})
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='draft',name=co.SAVE,arguments_delta=wire)])
        yield StreamChunk(finish_reason='tool_calls')
    _,_,_=await run_content_loop(r,p,h,q,model)
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert [it.blocks[0].text for it in doc.items]==TEXTS[:2]
    assert rounds==2


@pytest.mark.parametrize('raw,path',[
    ('{"text":"中文','/text'),
    ('{"document":{"items":[{"blocks":[{"text":"含\\\"引号、emoji😀','/document/items/0/blocks/0/text'),
    ('{"document":{"items":[{"blocks":[{"text":"完整"}],"title":"索引}','/document/items/0/title'),
    ('{"document":{"items":[{"blocks":[{"text":"完成"}]}]',None),
])
def test_structural_cursor_distinguishes_metadata_from_unfinished_prose(raw,path):
    assert repair._unfinished_string_path(raw)==path


def test_null_items_in_partial_arguments_do_not_crash_display():
    from services.handlers.chat.content_stream import partial_text
    assert partial_text('{"document":{"items":null}}','markdown_complete_v1') in (None,'')


def test_invalid_duplicate_append_cannot_poison_the_visible_prefix():
    state={'proposal_ref':'protected','arguments':{'text':'原稿'},'append_paths':{'/text':{'type':'string'}}}
    duplicate={'proposal_ref':'protected','patches':[{'op':'append','path':'/text','value':'后缀'}]*2}
    assert repair.preview_arguments(state,duplicate) is None
    assert state['arguments']=={'text':'原稿'}


async def test_new_items_cannot_close_delivery_while_the_original_text_is_still_cut():
    r,p,h,q=await prompt_case();full=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    cut=full.index('不改变扣带')+3;rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:raw=full[:cut]
        else:
            wire=continuation_for(r,q)
            if rounds==2:wire['continuation']['patches'].pop(0)
            raw=json.dumps(wire,ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='draft',name=co.SAVE,arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')
    sink,_,_=await run_content_loop(r,p,h,q,model)
    assert rounds==3
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert [item.blocks[0].text for item in doc.items]==TEXTS[:2]
    assert sink.text==co.render(doc)


async def test_unrecognized_rejection_still_cannot_reset_the_host_visible_prefix():
    from services.handlers.chat.content_stream import PromptPreview
    r,_,_,_=await prompt_case();blocks=[];sink=CollectingExecutionSink()
    raw=json.dumps({'document':delivery_document(TEXTS[:1])},ensure_ascii=False)
    await PromptPreview(r).update({0:{'name':co.SAVE,'arguments':raw}},blocks,sink,force=True)
    original=sink.text
    assert original and repair.read(r) is None
    changed=json.dumps({'document':delivery_document(['重写了全部原稿'])},ensure_ascii=False)
    await PromptPreview(r).update({0:{'name':co.SAVE,'arguments':changed}},blocks,sink,force=True)
    assert sink.text==original and r.checkpoint_base['_content_preview_v1']['visible_text']==original
    assert blocks[0]['text']==original
