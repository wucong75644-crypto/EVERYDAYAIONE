"""Display drafts early; publish executable content only after atomic commit."""
import asyncio
import copy
import json
import pytest
from services.adapters.types import StreamChunk,ToolCallDelta
from services.conversation_commands import SafePoint
from services.handlers.chat.content_stream import PromptPreview,delivery_id
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from tests.content_execution_fixtures import compile_all_saved_blocks
from tests.test_prompt_items_delivery import prompt_case,delivery_document,TEXTS
from tests.test_content_objects import run_content_loop,ref

@pytest.mark.parametrize('escaped',[False,True])
async def test_visible_before_generation_finishes_then_same_text_commits_and_compiles(escaped):
    r,p,h,q=await prompt_case(size={'aspect_ratio':'3:4','resolution':'2K'})
    texts=[TEXTS[1]+'\n中文🦌引号"反斜线\\',TEXTS[2]]
    authored=delivery_document(texts);raw=json.dumps({'document':authored},ensure_ascii=escaped)
    sink=CollectingExecutionSink();events=[];model_done=False;committed=False
    original=sink.on_block;wire_events=[]
    async def show(block):
        wire_events.append(copy.deepcopy(block))
        await original(block)
        visible=next((b for b in sink.blocks if b.get("content_delivery_id")==block.get("content_delivery_id")), block)
        events.append(copy.deepcopy(visible))
        if block.get('content_delivery_id'):
            if block.get('content_artifact_id'):
                assert model_done and committed
                row,=co.catalog(r.task_execution_state)
                assert row['artifact_id']==block['content_artifact_id']
            else:
                assert block.get('type') in ('content_text_delta','text') and not co.catalog(r.task_execution_state)
    sink.on_block=show
    async def checkpoint(point,payload):
        nonlocal committed
        if point is SafePoint.AFTER_TOOL and co.catalog(r.task_execution_state):committed=True
        return {'outcome':'saved'}
    r._replay_checkpoint_callback=checkpoint
    async def model(**kwargs):
        nonlocal model_done
        start=0
        first=raw.index(json.dumps(texts[0],ensure_ascii=escaped))+len(json.dumps(texts[0][:24],ensure_ascii=escaped))-1
        for end in [first,first+(len(raw)-first)//2,len(raw)]:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans' if start==0 else None,
                name=co.SAVE if start==0 else None,arguments_delta=raw[start:end])])
            if start==0:
                assert events and events[-1]['content_incomplete']
                assert not model_done
            await asyncio.sleep(.11)
            start=end
        model_done=True
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,totals=await run_content_loop(r,p,h,q,model,sink=sink)
    draft=[b for b in events if b.get('content_delivery_id') and not b.get('content_artifact_id')]
    assert len(draft)>=2 and draft[0]['text']!=draft[-1]['text']
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    shown,=[b for b in blocks if b.get('type')=='text']
    assert shown['text']==co.render(doc)==totals.text==sink.text
    assert shown['content_incomplete'] is False
    assert len({b['content_delivery_id'] for b in events if b.get('content_delivery_id')})==1
    assert sink.blocks==blocks
    assert [b['type'] for b in wire_events][-1]=='content_delivery_status'
    assert 'text' not in wire_events[-1]
    assert ''.join(b['chunk'] for b in wire_events if b['type']=='content_text_delta')==shown['text']
    for index,text in enumerate(texts,1):
        args,_=compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(row,index))
        assert args['prompt']==text and args['aspect_ratio']=='3:4' and args['resolution']=='2K'
    h._execute_tool_calls.assert_not_awaited()

async def test_truncated_parameters_leave_uncommitted_preview_not_an_executable_plan():
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink()
    raw=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    async def model(**kwargs):
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw[:len(raw)//2])])
        yield StreamChunk(finish_reason='length')
    _,blocks,_=await run_content_loop(r,p,h,q,model,sink=sink)
    assert not co.catalog(r.task_execution_state)
    draft,notice=[b for b in blocks if b.get('content_delivery_id')]
    assert draft['content_incomplete'] and not draft.get('content_artifact_id')
    assert notice['task_status']=='partial' and ':save-status:' in notice['content_delivery_id']
    assert all(not b.get('content_artifact_id') for b in sink.blocks)
    h._execute_tool_calls.assert_not_awaited()

async def test_checkpoint_failure_never_promotes_visible_draft():
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink();raw=json.dumps({'document':delivery_document(TEXTS[:2])})
    async def checkpoint(point,payload):
        if point is SafePoint.AFTER_TOOL:raise RuntimeError('checkpoint unavailable')
        return {'outcome':'saved'}
    r._replay_checkpoint_callback=checkpoint
    async def model(**kwargs):
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')
    with pytest.raises(RuntimeError,match='checkpoint unavailable'):
        await run_content_loop(r,p,h,q,model,sink=sink)
    assert not co.catalog(r.task_execution_state)
    assert sink.blocks and all(not b.get('content_artifact_id') for b in sink.blocks)
    assert all(b.get('content_incomplete') for b in sink.blocks if b.get('content_delivery_id'))

async def test_partial_decoder_retains_split_unicode_and_never_shows_internal_fields():
    r,_,_,_=await prompt_case();preview=PromptPreview(r);blocks=[];sink=CollectingExecutionSink()
    raw='{"document":{"title":"设计","items":[{"title":"一","body":"中文\\n海洋'
    calls={0:{'name':co.SAVE,'arguments':raw}}
    await preview.update(calls,blocks,sink,force=True)
    before=copy.deepcopy(blocks)
    calls[0]['arguments']=raw+'\\u4e'
    await preview.update(calls,blocks,sink,force=True)
    assert blocks==before
    calls[0]['arguments']=raw+'\\u4e16界","notes":"internal-token","materials":[]}]}}'
    await preview.update(calls,blocks,sink,force=True)
    assert '中文\n海洋世界' in blocks[0]['text'] and 'internal-token' not in blocks[0]['text']
    assert len(blocks)==len(sink.blocks)==1

async def test_repaired_save_promotes_the_original_preview_without_replaying_body():
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:
            doc=delivery_document(TEXTS[:2]);doc['items'][0]['options']={'aspect_ratio':'invalid-ratio'}
            args={'document':doc}
        else:
            from tests.test_save_parameter_repair import patches
            args=patches(r)
        raw=json.dumps(args,ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,_=await run_content_loop(r,p,h,q,model,sink=sink)
    assert rounds==2
    row,=co.catalog(r.task_execution_state)
    shown,=[b for b in blocks if b.get('content_delivery_id')]
    assert shown['content_artifact_id']==row['artifact_id'] and shown['content_incomplete'] is False
    assert len([b for b in sink.blocks if b.get('content_delivery_id')])==1

async def test_pause_after_complete_proposal_resumes_save_without_regenerating_body():
    from services.conversation_commands import ConversationCommand,CommandType
    from services.conversation_state import ConversationPauseRequested
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink();snapshots=[];rounds=0;paused=False
    async def checkpoint(point,payload):
        nonlocal paused
        snapshots.append(copy.deepcopy(payload))
        if point is SafePoint.BEFORE_TOOL and not paused:
            paused=True
            r.push(ConversationCommand('pause',CommandType.PAUSE,r.conversation_id,r.task_id,r.turn_id))
        return {'outcome':'saved'}
    r._replay_checkpoint_callback=checkpoint
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        assert rounds==1,'Resume must use the persisted original tool arguments'
        raw=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')
    blocks=[]
    with pytest.raises(ConversationPauseRequested):
        await run_content_loop(r,p,h,q,model,blocks,sink=sink)
    assert not co.catalog(r.task_execution_state)
    assert all(not b.get('content_artifact_id') for b in sink.blocks)
    # Same authenticated input and durable proposal; the normal content loop owns replay.
    await run_content_loop(r,p,h,q,model,blocks,sink=sink)
    row,=co.catalog(r.task_execution_state)
    assert rounds==1 and len([b for b in blocks if b.get('content_delivery_id')])==1
    assert next(b for b in blocks if b.get('content_delivery_id'))['content_artifact_id']==row['artifact_id']

async def test_cancel_during_arguments_never_saves_or_publishes_success():
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink()
    raw=json.dumps({'document':delivery_document(TEXTS[:2])},ensure_ascii=False)
    async def model(**kwargs):
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw[:len(raw)//2])])
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run_content_loop(r,p,h,q,model,sink=sink)
    assert not co.catalog(r.task_execution_state)
    assert sink.blocks and all(not b.get('content_artifact_id') for b in sink.blocks)
    assert all(b.get('content_incomplete') for b in sink.blocks if b.get('content_delivery_id'))

async def test_delivery_updates_its_own_text_when_unrelated_text_repeats_the_same_words():
    sink=CollectingExecutionSink()
    draft={'type':'text','text':'重复正文','content_delivery_id':'host-delivery','content_incomplete':True}
    await sink.on_block(draft)
    await sink.on_text('重复正文')
    await sink.on_block({**draft,'text':'完整正文'})
    assert sink.text=='完整正文重复正文'
    assert sink.blocks==[{**draft,'text':'完整正文'}]

async def test_prose_after_partial_parameters_repairs_without_duplicate_intro_or_preview():
    r,p,h,q=await prompt_case();sink=CollectingExecutionSink();rounds=0;intro='下面是两条独立方案。'
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        doc=delivery_document(TEXTS[:2])
        raw=json.dumps({'document':doc},ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='plans',name=co.SAVE,arguments_delta=raw[:len(raw)//2])])
        if rounds==1:yield StreamChunk(content=intro)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,arguments_delta=raw[len(raw)//2:])])
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,totals=await run_content_loop(r,p,h,q,model,sink=sink)
    assert rounds==1
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert totals.text==sink.text
    assert co.render(doc) in sink.text
    assert len([b for b in sink.blocks if b.get('content_delivery_id')])==1
    assert sink.text.count(intro)==1


async def test_index_title_never_leaks_as_a_temporary_visible_heading():
    r,p,h,q=await prompt_case();preview=PromptPreview(r);blocks=[];sink=CollectingExecutionSink()
    await preview.update({0:{'name':co.SAVE,'arguments':'{"document":{"title":"检索索引",'}},blocks,sink,force=True)
    assert not blocks
    raw=json.dumps({'document':{'title':'检索索引','items':[{'blocks':[{'text':'# 真正标题\n\n正文'}]}]}},ensure_ascii=False)
    await preview.update({0:{'name':co.SAVE,'arguments':raw}},blocks,sink,force=True)
    assert blocks[0]['text']=='# 真正标题\n\n正文' and blocks[0]['content_append_only']


async def test_late_shared_blocks_stream_in_model_order_without_changing_saved_block_structure():
    from services.handlers.chat.content_stream import partial_text
    r,p,h,q=await prompt_case()
    document=delivery_document(['# 方案一\n\n正文一。', '# 方案二\n\n正文二。'])
    document['shared_blocks']=[{'title':'共享索引','text':'## 共用说明\n\n模型最后写的原文。'}]
    raw=json.dumps({'document':document},ensure_ascii=False)
    sink=CollectingExecutionSink();events=[]
    original=sink.on_block
    async def show(block):
        events.append(copy.deepcopy(block));await original(block)
    sink.on_block=show
    async def model(**kwargs):
        split=raw.index(', "shared_blocks"')
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='late-shared',name=co.SAVE,arguments_delta=raw[:split])])
        assert sink.text=='# 方案一\n\n正文一。\n\n# 方案二\n\n正文二。'
        await asyncio.sleep(.11)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,arguments_delta=raw[split:])])
        yield StreamChunk(finish_reason='tool_calls')
    _,blocks,totals=await run_content_loop(r,p,h,q,model,sink=sink)
    row,=co.catalog(r.task_execution_state);_,saved,_=co.load(r.task_execution_state,ref(row))
    display=partial_text(raw,'markdown_complete_v1')
    assert sink.text==totals.text==blocks[0]['text']==display
    assert sink.text.endswith(document['shared_blocks'][0]['text'])
    assert saved.shared_blocks[0].text==document['shared_blocks'][0]['text']
    assert [i.blocks[0].text for i in saved.items]==[i['blocks'][0]['text'] for i in document['items']]
    assert co.render(saved).startswith(document['shared_blocks'][0]['text'])
    assert events[-1]['type']=='content_delivery_status' and 'text' not in events[-1]
    assert ''.join(b['chunk'] for b in events if b['type']=='content_text_delta')==display
