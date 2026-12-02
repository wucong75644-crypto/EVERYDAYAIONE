"""Authoritative Markdown through streaming, immutable saves and native input."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from services.handlers.chat.content_stream import PromptPreview
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from services.task_execution.content_blocks import MARKDOWN_FORMAT, assign_document, block_hash, format_contract, render_plan
from services.task_execution.contracts import TaskError
from tests.test_content_objects import case, execute, call, ref


def authored():
    return {'title': '仅用于搜索的文档名', 'shared_blocks': [
        {'title': '分析', 'text': '## 参考图判断\n\n这是一张产品摄影图。'},
        {'title': '共同约束', 'text': '## 共同要求\n\n产品真实宽度20cm，保留结构。'}], 'items': [
        {'title': '搜索别名'+str(i), 'blocks': [
            {'title': '方案名称', 'text': '# 方案'+str(i)},
            {'title': '视觉', 'text': '## 画面要求\n\n柔和侧光。主体占画面70%。\r\n  原样空格。'},
            {'title': '负面', 'text': '## 限制\n\n禁止变形，禁止水印。'}],
         'options': {'aspect_ratio': '3:4', 'resolution': '1K'}} for i in (1,2)]}


async def saved():
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':authored()},'markdown-save')])
    row,=co.catalog(r.task_execution_state)
    artifact,doc,item=co.load(r.task_execution_state,ref(row))
    return r,p,h,q,row,artifact,doc,item


def choice(row,doc,item,ids=None):
    return {**ref(row),'plan_id':item.id,'block_ids':ids if ids is not None else
        [doc.shared_blocks[1].id,item.blocks[1].id,item.blocks[2].id]}


@pytest.mark.asyncio
async def test_exact_selection_reaches_native_proof_and_frozen_request():
    from services.handlers.chat_image_request import ChatImageInputResolver,freeze_image_request,verify_frozen_request
    from services.task_execution.direct_loop import image_plan_item
    r,p,h,q,row,artifact,doc,item=await saved()
    assert doc.text_format==MARKDOWN_FORMAT
    assert co.ContentRecord.model_validate_json(artifact.inline_text).document==doc
    assert '搜索别名' not in co.render(doc) and '仅用于搜索' not in co.render(doc)
    selection=choice(row,doc,item)
    native,binding=co.compile_input(r.task_execution_state,'generate_image',{},selection)
    expected='\n\n'.join([doc.shared_blocks[1].text,item.blocks[1].text,item.blocks[2].text])
    assert native['prompt']==expected and '参考图判断' not in expected and '# 方案1' not in expected
    assert binding['assembly']['block_ids']==selection['block_ids']
    assert binding['assembly']['body_sha256']==hashlib.sha256(expected.encode()).hexdigest()
    assert binding['assembly']['version']==2
    assert image_plan_item(r.task_execution_state,set(),native) is None
    owner=SimpleNamespace(_task_execution_state=r.task_execution_state,user_id=str(r.task_execution_state.actor_user_id),
        org_id=None,conversation_id=str(r.task_execution_state.conversation_id),personal_context_allowed=True,
        context_scope='user',workspace_user_id=str(r.task_execution_state.actor_user_id))
    resolver=ChatImageInputResolver(owner,base_revision=0,input_message_id='input')
    assert resolver.verify_content_object(native['source_prompt']['content_object'])['prompt']==expected
    altered=copy.deepcopy(native['source_prompt']['content_object'])
    altered['source']['block_ids']=[item.blocks[1].id]
    with pytest.raises(ValueError,match='CONTENT_PROOF_CHANGED'):
        resolver.verify_content_object(altered)
    frozen=freeze_image_request({k:v for k,v in native.items() if k!='references'},[],
        origin={'artifact_id':artifact.id},max_requests=1,max_credits=300)
    verify_frozen_request(frozen)
    assert frozen['prompt']==expected and frozen['aspect_ratio']=='3:4' and frozen['resolution']=='1K'
    assert not any(k in frozen for k in ('block_ids','blocks','text_format','plan_id'))
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('selector',['omitted','empty','duplicate','foreign','missing','wrong-plan'])
async def test_invalid_selection_is_rejected_before_dispatch(selector):
    r,p,h,q,row,_,doc,item=await saved();value=choice(row,doc,item)
    if selector=='omitted':value.pop('block_ids')
    elif selector=='empty':value['block_ids']=[]
    elif selector=='duplicate':value['block_ids']=[item.blocks[1].id]*2
    elif selector=='foreign':value['block_ids']=[doc.items[1].blocks[1].id]
    elif selector=='missing':value['block_ids']=['b_not_real']
    else:value['plan_id']=doc.items[1].id
    with pytest.raises(ValueError):co.compile_input(r.task_execution_state,'generate_image',{},value)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_selection_does_not_include_shared_and_keeps_saved_order():
    r,_,_,_,row,_,doc,item=await saved()
    native,_=co.compile_input(r.task_execution_state,'generate_image',{},
        choice(row,doc,item,[item.blocks[2].id,item.blocks[1].id]))
    assert native['prompt']==item.blocks[1].text+'\n\n'+item.blocks[2].text
    assert '产品真实宽度' not in native['prompt']
    forward,_=co.compile_input(r.task_execution_state,'generate_image',{},
        choice(row,doc,item,[item.blocks[1].id,item.blocks[2].id]))
    assert forward==native  # The proof also uses canonical saved order.


@pytest.mark.asyncio
async def test_selected_budget_ignores_unselected_long_analysis():
    from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
    from services.handlers.chat_image_request import default_chat_image_model
    r,p,h,q=case();p.content_controls_available=True
    value=authored();limit=IMAGE_MODEL_CONFIGS[default_chat_image_model('text_to_image')]['max_prompt_length']
    value['shared_blocks'][0]['text']='分析'*(limit//2+10)
    await execute(r,p,h,q,[call(co.SAVE,{'document':value},'long-analysis')])
    row,=co.catalog(r.task_execution_state);_,doc,item=co.load(r.task_execution_state,ref(row))
    native,_=co.compile_input(r.task_execution_state,'generate_image',{},choice(row,doc,item,[item.blocks[1].id]))
    assert native['prompt']==item.blocks[1].text
    with pytest.raises(TaskError,match='CONTENT_IMAGE_PROMPT_TOO_LONG'):
        co.compile_input(r.task_execution_state,'generate_image',{},choice(row,doc,item,[doc.shared_blocks[0].id]))


@pytest.mark.asyncio
async def test_index_edit_and_multiblock_read_preserve_markdown(monkeypatch):
    from services.handlers.chat import content_tools
    r,p,h,q,row,_,doc,item=await saved()
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':{
        'artifact_id':row['artifact_id'],'block_ids':[item.blocks[1].id,item.blocks[2].id]}},'read-two')])
    result=json.loads(p.messages[-1]['content'])
    assert len(result['items'])==1 and len(result['item']['blocks'])==2
    assert result['format_contract']['text_format']==MARKDOWN_FORMAT
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{'plan_id':item.id,'item':{
        'block_ops':[{'op':'replace','block_id':item.blocks[1].id,'title':'新的搜索词'}]}}]},'index-only')])
    current,=co.catalog(r.task_execution_state);_,updated,_=co.load(r.task_execution_state,ref(current))
    assert updated.text_format==MARKDOWN_FORMAT and co.render(updated)==co.render(doc)
    assert block_hash(updated,updated.items[0])==block_hash(doc,item)
    assert updated.items[0].blocks[1].title=='新的搜索词'
    assert current['revision']==2 and updated.items[1]==doc.items[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('index_position',['before','after','absent'])
async def test_preview_depends_on_text_not_index_order(index_position):
    runtime,*_=case();preview=PromptPreview(runtime);sink=CollectingExecutionSink();blocks=[]
    start='{"document":{"items":[{'
    if index_position=='before':start+='"title":"方案索引",'
    start+='"blocks":[{'
    if index_position=='before':start+='"title":"章节索引",'
    raw=start+'"text":"# 方案一\\n\\n## 实际副标题\\n\\n正文'
    await preview.update({0:{'name':co.SAVE,'arguments':raw}},blocks,sink,force=True)
    assert blocks[-1]['text']=='# 方案一\n\n## 实际副标题\n\n正文'
    first=blocks[-1]['text']
    raw+='"'+(',"title":"晚到章节索引"' if index_position=='after' else '')+'}]'
    raw+=(',"title":"晚到方案索引"' if index_position=='after' else '')+'}]}}'
    await preview.update({0:{'name':co.SAVE,'arguments':raw}},blocks,sink,force=True)
    assert blocks[-1]['text']==first and len(sink.blocks)==1
    doc=co.SaveContent.model_validate_json(raw).document.model_copy(update={'text_format':MARKDOWN_FORMAT})
    assert co.render(assign_document(doc,'seed'))==first


@pytest.mark.asyncio
async def test_index_without_text_has_no_visible_heading():
    runtime,*_=case();preview=PromptPreview(runtime);sink=CollectingExecutionSink()
    await preview.update({0:{'name':co.SAVE,'arguments':
        '{"document":{"items":[{"title":"索引","blocks":[{"title":"章节索引"'}},[],sink,force=True)
    assert not sink.blocks


def test_legacy_serialization_render_and_hash_are_unchanged():
    doc=co.ContentDocument.model_validate({'version':3,'items':[{'id':'p_old','title':'旧主标题','blocks':[
        {'id':'b_old','title':'旧副标题','text':'旧正文'}]}]})
    assert 'text_format' not in doc.model_dump()
    assert co.render(doc)=='# 旧主标题\n\n## 旧副标题\n\n旧正文'
    assert render_plan(doc,doc.items[0])=='## 旧副标题\n\n旧正文'
    assert block_hash(doc,doc.items[0])==hashlib.sha256('## 旧副标题\n\n旧正文'.encode()).hexdigest()
    assert format_contract(doc)['text_format']=='legacy'


@pytest.mark.asyncio
async def test_old_block_revision_stays_legacy(monkeypatch):
    from services.handlers.chat import content_tools
    monkeypatch.setenv('CONTENT_MARKDOWN_COMPLETE_ENABLED','false')
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':authored()},'legacy-save')])
    row,=co.catalog(r.task_execution_state);_,old,item=co.load(r.task_execution_state,ref(row))
    monkeypatch.setenv('CONTENT_MARKDOWN_COMPLETE_ENABLED','true')
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(row)},'legacy-read')])
    assert json.loads(p.messages[-1]['content'])['format_contract']['text_format']=='legacy'
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{'plan_id':item.id,'item':{
        'block_ops':[{'op':'replace','block_id':item.blocks[1].id,'text':'旧格式修订正文'}]}}]},'legacy-edit')])
    current,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(current))
    assert doc.text_format is None and co.render(doc).startswith('# 分析')
    native,_=co.compile_input(r.task_execution_state,'generate_image',{},ref(current))
    assert '## 视觉\n\n旧格式修订正文' in native['prompt']


@pytest.mark.asyncio
@pytest.mark.parametrize('staged_format',[None,MARKDOWN_FORMAT])
async def test_durable_proposal_keeps_its_format_across_rollout_switch(monkeypatch,staged_format):
    monkeypatch.setenv('CONTENT_MARKDOWN_COMPLETE_ENABLED','false' if staged_format else 'true')
    r,p,h,q=case();p.content_controls_available=True
    proposal=call(co.SAVE,{'document':authored()},'staged-before-restart')
    r.checkpoint_base['_content_response_v1']={'version':2,'phase':'proposed','calls':[proposal],
        **({'text_format':staged_format} if staged_format else {})}
    await execute(r,p,h,q,[proposal])
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert doc.text_format==staged_format


@pytest.mark.asyncio
async def test_selected_text_keeps_original_material_roles_and_size_options():
    from tests.test_content_objects import document
    r,p,h,q=case();p.content_controls_available=True
    value=document();value.pop('notes',None)
    for item in value['items']:
        item['blocks']=[{'text':'## 产品视觉\n\n'+item.pop('body')}]
    await execute(r,p,h,q,[call(co.SAVE,{'document':value},'with-materials')])
    row,=co.catalog(r.task_execution_state);_,doc,item=co.load(r.task_execution_state,ref(row,2))
    native,_=co.compile_input(r.task_execution_state,'generate_image',{},
        {**ref(row,2),'block_ids':[item.blocks[0].id]})
    assert native['prompt']==item.blocks[0].text and native['mode']=='image_to_image'
    assert native['references']==[{'message_id':'original','content_index':1,'role':'原产品'}]
    assert native['aspect_ratio']=='1:1' and native['resolution']=='1K' and native['output_format']=='png'


@pytest.mark.asyncio
async def test_model_visible_selector_requires_blocks_for_actual_new_format_handle():
    from jsonschema import Draft202012Validator
    from services.task_execution.image_reference_catalog import ImageReferences
    r,_,_,_,row,_,doc,item=await saved()
    refs=ImageReferences({'input_message_id':'current','saved_groups':co.catalog(r.task_execution_state,for_model=True)})
    schema=refs.schema({'function':{'name':'generate_image','parameters':{'type':'object',
        'properties':{'content_source':co.selection_parameters(co.ImageContentReference)},
        'required':['content_source']}}})['function']['parameters']
    source=refs.encode(choice(row,doc,item))
    source.pop('sha256')  # Public handles replace native integrity selectors.
    Draft202012Validator(schema).validate({'content_source':source})
    source.pop('block_ids')
    assert list(Draft202012Validator(schema).iter_errors({'content_source':source}))


@pytest.mark.asyncio
async def test_index_rename_preserves_receipt_but_selected_text_change_invalidates_it(monkeypatch):
    from services.handlers.chat import content_tools
    r,p,h,q,row,artifact,doc,item=await saved()
    native,_=co.compile_input(r.task_execution_state,'generate_image',{},choice(row,doc,item,[item.blocks[1].id]))
    body=json.dumps({'normalized':native})
    # A completed recipe ledger fixture; no supplier request or image claim.
    recipe=artifact.model_copy(update={'id':'recorded-image-recipe','reference':'task-text:recipe',
        'inline_text':body,'sha256':hashlib.sha256(body.encode()).hexdigest(),
        'validations':('image.direct.recipe',)})
    r.task_execution_state=r.task_execution_state.model_copy(update={'artifacts':(*r.task_execution_state.artifacts,recipe)})
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(row)},'read-index')])
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{'item_index':1,'item':{'title':'改索引名'}}]},'rename-index')])
    current,=co.catalog(r.task_execution_state)
    receipts=co.content_image_receipts(r.task_execution_state)
    assert (current['artifact_id'],1) in receipts
    repeated=co.repeat_image_reference(r.task_execution_state,ref(current))
    assert repeated['block_ids']==[item.blocks[1].id]
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(current)},'read-text')])
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(current),'updates':[{'item_index':1,'item':{'block_ops':[
        {'op':'replace','block_id':item.blocks[1].id,'text':'## 画面要求\n\n改成正面光。'}]}}]},'change-text')])
    updated,=co.catalog(r.task_execution_state)
    assert updated['revision']==3
    assert (updated['artifact_id'],1) not in co.content_image_receipts(r.task_execution_state)
