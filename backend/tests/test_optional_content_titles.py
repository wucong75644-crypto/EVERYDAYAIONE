"""Optional authored headings preserve text, identities and exact image arguments."""
import copy
import json
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator

from schemas.message import TextPart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import content_tools
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from tests.content_execution_fixtures import compile_all_saved_blocks
from services.task_execution.content_block_contract import save_schema
from services.task_execution.content_blocks import ContentBlock, BlockOperation, apply_operations, render_plan
from tests.test_content_objects import case, ref, run_content_loop
from tests.test_model_directed_loop import execute
from tests.model_update_fixtures import call
from tests.semantic_fixtures import semantic_request


def chunks(arguments):
    raw = json.dumps(arguments, ensure_ascii=False)
    for pos in range(0, len(raw), 19):
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,
            **({'name': co.SAVE, 'id': 'optional-title-author'} if pos == 0 else {}),
            arguments_delta=raw[pos:pos+19])])
    yield StreamChunk(finish_reason='tool_calls')


@pytest.mark.parametrize('value', [
    {'text': '正文'}, {'document': {'items': [{'blocks': [{'text': '正文'}]}]}},
    {'base': {'artifact_id': 'content-a'}, 'updates': [{'item_index': 1, 'item': {'clear_title': True}}]},
    {'base': {'artifact_id': 'content-a'}, 'updates': [{'item_index': 1, 'item': {'block_ops': [
        {'op': 'add', 'text': '无标题的新段落'}, {'op': 'replace', 'block_id': 'b_a', 'clear_title': True}]}}]},
])
def test_optional_forms_have_matching_native_and_public_schema(value):
    schema = save_schema()['function']['parameters']
    Draft202012Validator(schema).validate(value)
    assert co.SaveContent.model_validate(value)


@pytest.mark.parametrize('value', [
    {'text': '正文', 'document': {'items': [{'blocks': [{'text': '重复'}]}]}},
    {'text': '正文', 'base': {'artifact_id': 'a'}, 'updates': [{'item_index': 1, 'item': {'title': '新'}}]},
    {'document': {'items': [{'blocks': [{'text': '正文'}], 'options': {'color_mode': 'CMYK', 'package_form': '翻盖盒'}}]}},
    {'text': None}, {'text': ''}, {'document': {'items': []}},
    {'document': {'title': None, 'items': [{'blocks': [{'text': '正文'}]}]}},
    {'document': {'items': [{'blocks': [{'title': None, 'text': '正文'}]}]}},
    {'document': {'items': [{'blocks': [{'title': '', 'text': '正文'}]}]}},
    {'base': {'artifact_id': 'a'}, 'updates': [{'item_index': 1, 'item': {'title': '新', 'clear_title': True}}]},
    {'base': {'artifact_id': 'a'}, 'updates': [{'item_index': 1, 'item': {'block_ops': [
        {'op': 'replace', 'block_id': 'b_a', 'title': '新', 'clear_title': True}]}}]},
])
def test_ambiguous_or_invalid_payloads_are_rejected_by_schema(value):
    assert not Draft202012Validator(save_schema()['function']['parameters']).is_valid(value)


@pytest.mark.parametrize('text', ['窗边的茶还温着。', '  原文 🦌\r\n第二行。  \r\n',
    '- 第一项\n- 第二项\n\n| 名称 | 内容 |\n| --- | --- |\n| 本子 | 保真 |\n\n```json\n{"body":"不重写"}\n```'])
async def test_plain_text_stream_commit_read_and_image_prompt_are_identical(text, monkeypatch):
    saved = []
    async def checkpoint(point, payload):
        saved.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}
    r, p, h, q = case(checkpoint)
    q = semantic_request(replace(q, content=[TextPart(text='随便写一段，保存供后续使用。')]), 'write')
    samples, events = [], []
    class Sink(CollectingExecutionSink):
        async def on_block(self, block):
            events.append(copy.deepcopy(block))
            if block.get('content_delivery_final'):
                assert saved[-1]['_content_response_v1']['phase'] == 'committed'
                assert block['content_artifact_id'] == saved[-1]['_content_response_v1']['artifact_id']
            await super().on_block(block)
    async def model(**kwargs):
        samples.append(kwargs)
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        Draft202012Validator(tool['parameters']).validate({'text': text})
        for chunk in chunks({'text': text}):
            yield chunk
    sink, blocks, totals = await run_content_loop(r, p, h, q, model, sink=Sink())
    assert len(samples) == 1
    row, = co.catalog(r.task_execution_state)
    artifact, document, item = co.load(r.task_execution_state, ref(row))
    assert document.title is None and item.title is None and item.blocks[0].title is None
    assert item.id and item.blocks[0].id and item.blocks[0].text == text
    assert totals.text == sink.text == co.render(document) == text
    deltas = [e for e in events if e['type'] == 'content_text_delta']
    assert deltas and ''.join(e['chunk'] for e in deltas) == text
    offset = 0
    for event in deltas:
        assert event['content_offset'] == offset
        offset += len(event['chunk'].encode('utf-8'))
    assert events[-1]['type'] == 'content_delivery_status' and 'text' not in events[-1]
    assert events[-1]['content_delivery_final'] and blocks[-1]['text'] == text
    stored = json.loads(artifact.inline_text)['document']
    assert 'title' not in stored and 'title' not in stored['items'][0]
    assert 'title' not in stored['items'][0]['blocks'][0]
    assert row['items'][0]['title'] == '第1项'  # Catalog label only.
    monkeypatch.setattr(content_tools, 'check_source_scope', lambda *_: None)
    h.db = None
    await execute(r,p,h,q,[call(content_tools.READ, {'content_source': {
        'artifact_id': row['artifact_id'], 'plan_id': item.id}}, 'read-plain')])
    read = json.loads(p.messages[-1]['content'])
    assert read['ok'] and read['item']['blocks'][0]['text'] == text
    native, proof = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row))
    assert native['prompt'] == proof['text'] == text
    assert native['mode'] == 'text_to_image' and native['references'] == []
    assert '第1项' not in native['prompt'] and 'None' not in native['prompt']
    h._execute_tool_calls.assert_not_awaited()


async def test_multiplan_partial_read_clear_titles_and_actual_image_arguments(monkeypatch):
    from tests.test_prompt_items_delivery import prompt_case, delivery_chunks
    r,p,h,q = await prompt_case(size={'aspect_ratio': '3:4', 'resolution': '2K'})
    authored = {'title': '内部索引名', 'shared_blocks': [{'title': '共同要求', 'text': '- 保留产品形状。'}],
        'items': [{'title': '针脚情书', 'blocks': [{'title': '画面要求', 'text': '- 柔光。\n- 保留皮纹。'},
                                                {'title': '负面限制', 'text': '不变形。'}]},
                  {'blocks': [{'text': '月相邮戳。\r\n  保留产品缝线。'}]}]}
    async def model(**kwargs):
        for chunk in delivery_chunks(authored): yield chunk
    sink, blocks, _ = await run_content_loop(r,p,h,q,model)
    row, = co.catalog(r.task_execution_state)
    artifact, old, _ = co.load(r.task_execution_state, ref(row))
    assert '内部索引名' not in sink.text
    assert sink.text.startswith('- 保留产品形状。\n\n- 柔光。')
    first, second = old.items
    source_message = str(r.task_bootstrap.input_message_id)
    from tests.semantic_fixtures import content_followup_window
    q = content_followup_window(r,p,q,'修改第一条的索引标题，正文保持不变。')
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source': {
        'artifact_id':row['artifact_id'],'plan_id':second.id}},'only-second')])
    read = json.loads(p.messages[-1]['content'])
    assert len(read['items']) == 1 and read['items'][0]['id'] == second.id
    assert '柔光' not in json.dumps(read,ensure_ascii=False)
    # A single block read cannot grant a whole-plan title change.
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source': {
        'artifact_id':row['artifact_id'],'block_ids':[first.blocks[0].id]}},'partial-first')])
    p.content_controls_available = True
    q = semantic_request(q,'write',content_change='body')
    p.model_visible_tools = {}
    p.content_visible_tools = {co.SAVE: content_tools.model_tools([co.save_schema(r)],
        revise_saved=True, saved_text_available=True)[0]['function']}
    before = r.task_execution_state
    await execute(r,p,h,q,[call(co.SAVE,{'base':{'artifact_id':row['artifact_id'],'revision':row['revision']},'updates':[{
        'plan_id':first.id,'item':{'clear_title':True}}]},'unread-title')])
    assert r.task_execution_state is before
    assert json.loads(p.messages[-1]['content'])['code']=='CONTENT_READ_REQUIRED', json.loads(p.messages[-1]['content']).get('issues')
    await execute(r,p,h,q,[call(co.SAVE,{'base':{'artifact_id':row['artifact_id'],'revision':row['revision']},'updates':[{
        'plan_id':first.id,'item':{'clear_title':True,'block_ops':[
            {'op':'replace','block_id':first.blocks[0].id,'text':'局部修改不能越权清除方案标题。'}]}}]},'partial-mixed-title')])
    assert r.task_execution_state is before and 'CONTENT_READ_REQUIRED' in p.messages[-1]['content']
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source': {
        'artifact_id':row['artifact_id'],'plan_id':first.id}},'full-first')])
    await execute(r,p,h,q,[call(co.SAVE,{'base':{'artifact_id':row['artifact_id'],'revision':row['revision']},'updates':[{'plan_id':first.id,'item':{
        'clear_title':True,'block_ops':[{'op':'replace','block_id':first.blocks[0].id,'clear_title':True}]}}]},'clear-titles')])
    assert json.loads(p.messages[-1]['content'])['ok'], p.messages[-1]
    latest, = co.catalog(r.task_execution_state)
    _, doc, cleared = co.load(r.task_execution_state,ref(latest))
    assert cleared.title is None and cleared.blocks[0].title is None
    assert cleared.id == first.id and cleared.blocks[0].id == first.blocks[0].id
    assert doc.items[1] == second and cleared.blocks[0].text == first.blocks[0].text
    assert doc.shared_blocks == old.shared_blocks
    for index in (1,2):
        native,proof = compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(latest,index))
        assert native['prompt'] == render_plan(doc,doc.items[index-1])
        assert native['aspect_ratio']=='3:4' and native['resolution']=='2K'
        assert native['references'][0]['message_id']==source_message
        assert ('柔光' in native['prompt']) == (index == 1)
        assert ('月相' in native['prompt']) == (index == 2)
    # Index title clearing leaves the original execution text byte-identical.
    old_input,_ = compile_all_saved_blocks(before,'generate_image',{},ref(row))
    assert old_input['prompt']=='- 保留产品形状。\n\n- 柔光。\n- 保留皮纹。\n\n不变形。'
    h._execute_tool_calls.assert_not_awaited()


def test_untitled_add_and_explicit_title_clear_are_atomic():
    blocks=(ContentBlock(id='b1',title='已有标题',text='原文'),)
    changed=apply_operations(blocks,[BlockOperation(op='replace',block_id='b1',clear_title=True),
        BlockOperation(op='add',text='新段落')],'seed')
    assert changed[0].title is None and changed[0].id=='b1' and changed[0].text=='原文'
    assert changed[1].title is None and blocks[0].title=='已有标题'
    with pytest.raises(ValueError): BlockOperation(op='replace',block_id='b1',title='冲突',clear_title=True)


def test_frontend_replay_fixture_uses_the_same_host_rendered_content():
    from pathlib import Path
    rows=json.loads(Path(__file__).with_name('fixtures').joinpath('optional_content_display.json').read_text())
    for row in rows:
        assert co.render(co.ContentDocument.model_validate(row['document']))==row['text']


async def test_plain_text_checkpoint_failure_recovers_same_id_without_new_model():
    from services.conversation_commands import SafePoint
    from services.task_execution.content_delivery import KEY
    async def crash(point,payload):
        if point==SafePoint.AFTER_TOOL:raise RuntimeError('simulated commit failure')
        return {'outcome':'saved'}
    r,p,h,q=case(crash)
    q=semantic_request(q,'write')
    text='  完整正文。\r\n- 限制完整保留。'
    async def original(**kwargs):
        for chunk in chunks({'text':text}):yield chunk
    with pytest.raises(RuntimeError,match='simulated commit failure'):
        await run_content_loop(r,p,h,q,original)
    assert not co.catalog(r.task_execution_state)
    assert r.checkpoint_base[KEY]['phase']=='proposed'
    proposal=copy.deepcopy(r.checkpoint_base[KEY])
    async def success(*args,**kwargs):return {'outcome':'saved'}
    r._replay_checkpoint_callback=success
    p.messages=copy.deepcopy(r.checkpoint_base['messages'])
    async def no_model(**kwargs):
        pytest.fail('Recovery must not rewrite or resample authored text')
        yield
    _,blocks,_=await run_content_loop(r,p,h,q,no_model)
    assert blocks[-1]['text']==text and blocks[-1]['content_delivery_final']
    assert r.checkpoint_base[KEY]['logical_delivery_id']==proposal['logical_delivery_id']
    row,=co.catalog(r.task_execution_state)
    assert compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(row))[0]['prompt']==text


def test_flat_model_schema_keeps_title_clear_conflict_and_current_options_contract():
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    public=ModelReferenceBoundary(None).schema(content_tools.model_tools([save_schema()],revise_saved=True))[0]['function']['parameters']
    validator=Draft202012Validator(public)
    base={'artifact_id':'content-example','item_index':1}
    assert validator.is_valid({'base':base,'updates':[{'item_index':1,'clear_title':True}]})
    assert not validator.is_valid({'base':base,'updates':[{'item_index':1,'clear_title':True,'title':'同时清除与改名'}]})
    assert not validator.is_valid({'base':base,'updates':[{'item_index':1,'options':{'color_mode':'CMYK'}}]})
    assert validator.is_valid({'base':base,'updates':[{'item_index':1,'options':{'resolution':'2K'}}]})
