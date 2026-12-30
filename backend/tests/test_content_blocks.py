"""Block edits preserve identity, scope and exact native execution input."""
import json
import pytest
from services.task_execution import content_objects as co
from services.task_execution.content_blocks import ContentBlock, BlockOperation, apply_operations, render_plan
from services.task_execution.content_block_contract import save_schema
from services.task_execution.contracts import TaskError
from services.tools.argument_validation import _issues
from tests.test_content_objects import case, execute, call, ref


def compile_saved_input(state, name, arguments, reference):
    # These whole-plan tests explicitly select every current block. Selection
    # rejection and partial execution are exercised in test_markdown_complete.
    if name == 'generate_image' and 'block_ids' not in reference:
        _, doc, item = co.load(state, reference)
        if doc.text_format:
            reference = {**reference, 'block_ids': [b.id for b in (*doc.shared_blocks, *item.blocks)]}
    return co.compile_input(state, name, arguments, reference)


def draft():
    return {'title': '两套任意格式方案', 'shared_blocks': [{'title': '共同限制', 'text': '## 共同限制\n\n保留产品。\n禁止水印。'}],
        'items': [{'title': '主题'+str(i), 'blocks': [
            {'title': '视觉', 'text': '## 视觉\n\n| 颜色 | 要求 |\n|---|---|\n| 蓝 | 低饱和 |'},
            {'title': '光效', 'text': '## 光效\n\n柔光 🦌\r\n  保留空格。'}],
            'options': {'aspect_ratio': '3:4', 'resolution': '1K'}} for i in range(2)]}


@pytest.mark.asyncio
async def test_save_blocks_display_read_and_compile_without_reauthoring():
    r,p,h,q=case();p.content_controls_available=True
    result=await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'block-save')])
    assert result, p.messages[-1]
    row,=co.catalog(r.task_execution_state)
    artifact,document,item=co.load(r.task_execution_state,ref(row,2))
    assert document.version==3 and all(it.id and all(b.id for b in it.blocks) for it in document.items)
    assert co.render(document)==result[0]['text']
    native,proof=compile_saved_input(r.task_execution_state,'generate_image',{},ref(row,2))
    assert native['prompt']==render_plan(document,item)
    assert native['prompt'].startswith('## 共同限制\n\n保留产品。')
    assert '柔光 🦌\r\n  保留空格。' in native['prompt']
    assert proof['text']==native['prompt'] and native['aspect_ratio']=='3:4'
    assert 'body' not in json.loads(artifact.inline_text)['document']['items'][1]
    from services.task_execution.direct_loop import image_plan_item
    assert image_plan_item(r.task_execution_state, set(), native) is None


def test_atomic_operations_order_scope_and_empty_plan():
    blocks=(ContentBlock(id='b1',title='一',text='甲'),ContentBlock(id='b2',title='二',text='乙'))
    ops=[BlockOperation(op='replace',block_id='b1',text='新甲'),BlockOperation(op='add',title='三',text='丙',before_id='b2')]
    changed=apply_operations(blocks,ops,'seed')
    assert [b.text for b in changed]==['新甲','丙','乙'] and changed[0].id=='b1'
    assert blocks[0].text=='甲' and changed[1].id==apply_operations(blocks,ops,'seed')[1].id
    with pytest.raises(TaskError,match='UNAVAILABLE'):
        apply_operations(blocks,[BlockOperation(op='replace',block_id='other-plan',text='错')],'seed')
    with pytest.raises(TaskError,match='CONTENT_PLAN_EMPTY'):
        apply_operations(blocks,[BlockOperation(op='delete',block_id='b1'),BlockOperation(op='delete',block_id='b2')],'seed')
    assert blocks[1].text=='乙'


def test_model_schema_and_examples_use_only_blocks():
    schema=save_schema()['function']['parameters']
    for sample in schema['examples']:
        assert not _issues(sample,schema,image_hints=False)
    item=schema['$defs']['ContentItem']['properties']
    assert 'body' not in item and 'id' not in item and 'blocks' in item
    assert not _issues({'base':{'artifact_id':'content-example','item_index':1},'updates':[
        {'plan_id':'p_actual','item':{'block_ops':[{'op':'replace','block_id':'b_actual','text':'完整新内容'}]}}]},schema,image_hints=False)


@pytest.mark.asyncio
async def test_partial_block_read_edits_only_that_block_and_version_conflicts_are_atomic(monkeypatch):
    from services.handlers.chat import content_tools
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'new')])
    row,=co.catalog(r.task_execution_state)
    _,original,_=co.load(r.task_execution_state,ref(row))
    plan=original.items[1]; first,second=plan.blocks
    monkeypatch.setattr(content_tools,'_check_identity',lambda *_:None);h.db=object()
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':{
        'artifact_id':row['artifact_id'],'revision':1,'block_ids':[first.id]}},'read-one')])
    reply=json.loads(p.messages[-1]['content'])
    assert reply['ok'] and reply['partial'] and reply['items'][0]['blocks']==[first.model_dump()]
    assert not reply['shared_blocks']
    before=r.task_execution_state
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{
        'plan_id':plan.id,'item':{'block_ops':[{'op':'replace','block_id':second.id,'text':'未读不能改'}]}}]},'unread')])
    assert r.task_execution_state is before and 'CONTENT_READ_REQUIRED' in p.messages[-1]['content']
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{
        'plan_id':plan.id,'item':{'block_ops':[{'op':'replace','block_id':first.id,'text':'产品20×30cm，主体居中，占画面70%。'}]}}]},'replace-read')])
    current,=co.catalog(r.task_execution_state)
    assert current['revision']==2,p.messages[-1]
    _,revised,_=co.load(r.task_execution_state,ref(current))
    assert revised.items[0]==original.items[0]
    assert revised.items[1].id==plan.id and revised.items[1].blocks[0].id==first.id
    assert revised.items[1].blocks[1]==second and revised.shared_blocks==original.shared_blocks
    native,proof=compile_saved_input(r.task_execution_state,'generate_image',{},
        {'artifact_id':current['artifact_id'],'revision':2,'plan_id':plan.id})
    assert '产品20×30cm，主体居中，占画面70%。' in native['prompt']
    assert native['prompt']==render_plan(revised,revised.items[1])
    assert proof['assembly']['plan_id']==plan.id and proof['assembly']['body_sha256']
    before=r.task_execution_state
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{
        'plan_id':plan.id,'item':{'options':{'resolution':'2K'}}}]},'stale')])
    assert r.task_execution_state is before and 'CONTENT_BASE_VERSION_CHANGED' in p.messages[-1]['content']


@pytest.mark.asyncio
async def test_multi_plan_reads_preserve_selection_order_and_options_revision_does_not_touch_text(monkeypatch):
    from services.handlers.chat import content_tools
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'create')])
    row,=co.catalog(r.task_execution_state);_,original,_=co.load(r.task_execution_state,ref(row))
    monkeypatch.setattr(content_tools,'_check_identity',lambda *_:None);h.db=object()
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':{
        'artifact_id':row['artifact_id'],'plan_ids':[original.items[1].id,original.items[0].id]}},'read-multi')])
    reply=json.loads(p.messages[-1]['content'])
    assert [it['id'] for it in reply['items']]==[original.items[1].id,original.items[0].id]
    assert reply['shared_blocks']==[b.model_dump() for b in original.shared_blocks]
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{
        'plan_id':original.items[1].id,'item':{'options':{'aspect_ratio':'1:1','resolution':'2K'}}}]},'spec-only')])
    current,=co.catalog(r.task_execution_state);_,revised,_=co.load(r.task_execution_state,ref(current))
    assert current['revision']==2
    assert revised.items[0]==original.items[0]
    assert revised.items[1].blocks==original.items[1].blocks
    native,_=compile_saved_input(r.task_execution_state,'generate_image',{},ref(current,2))
    assert native['prompt']==render_plan(original,original.items[1])
    assert native['aspect_ratio']=='1:1' and native['resolution']=='2K'


@pytest.mark.asyncio
async def test_legacy_read_is_one_lossless_block_and_only_edited_plan_upgrades(monkeypatch):
    from tests.test_content_objects import registered
    from services.handlers.chat import content_tools
    r,p,h,q,row=await registered();before=r.task_execution_state
    _,original,_=co.load(before,ref(row));old_native,_=compile_saved_input(before,'generate_image',{},ref(row))
    monkeypatch.setattr(content_tools,'_check_identity',lambda *_:None);h.db=object()
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(row,2)},'legacy-read')])
    view=json.loads(p.messages[-1]['content'])['item'];assert len(view['blocks'])==1
    assert view['blocks'][0]['text']==original.items[1].body
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{
        'plan_id':view['id'],'item':{'block_ops':[{'op':'replace','block_id':view['blocks'][0]['id'],'text':'完整新版'}]}}]},'upgrade')])
    current,=co.catalog(r.task_execution_state);_,revised,_=co.load(r.task_execution_state,ref(current))
    assert revised.version==3 and revised.items[0].body==original.items[0].body
    assert compile_saved_input(r.task_execution_state,'generate_image',{},ref(current))[0]['prompt']==old_native['prompt']
    assert revised.items[1].blocks[0].text=='完整新版'
    assert co.load(before,ref(row))[1]==original


@pytest.mark.asyncio
async def test_native_image_source_verifies_assembled_blocks_and_rejects_tampering():
    from types import SimpleNamespace
    from services.handlers.chat_image_request import ChatImageInputResolver
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'create-proof')])
    row,=co.catalog(r.task_execution_state);state=r.task_execution_state
    owner=SimpleNamespace(_task_execution_state=state,user_id=str(state.actor_user_id),org_id=None,
        conversation_id=str(state.conversation_id),personal_context_allowed=True,context_scope='user',
        workspace_user_id=str(state.actor_user_id))
    resolver=ChatImageInputResolver(owner,base_revision=0,input_message_id='input')
    native,_=compile_saved_input(state,'generate_image',{},ref(row,2))
    assert resolver.source_prompt(native['source_prompt'],native['prompt'])==native['source_prompt']
    assert resolver.verify_content_object(native['source_prompt']['content_object'])=={
        k:v for k,v in native.items() if k!='source_prompt'}
    with pytest.raises(ValueError):
        resolver.source_prompt(native['source_prompt'],'删掉共同限制')


@pytest.mark.asyncio
async def test_shared_edit_affects_all_prompts_and_cannot_use_another_scheme_block(monkeypatch):
    from services.handlers.chat import content_tools
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'create-shared')])
    row,=co.catalog(r.task_execution_state);_,original,_=co.load(r.task_execution_state,ref(row))
    monkeypatch.setattr(content_tools,'_check_identity',lambda *_:None);h.db=object()
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':{
        'artifact_id':row['artifact_id'],'all_items':True}},'read-shared')])
    before=r.task_execution_state
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'updates':[{'plan_id':original.items[0].id,'item':{
        'block_ops':[{'op':'replace','block_id':original.items[1].blocks[0].id,'text':'跨方案错误'}]}}]},'wrong-scope')])
    assert r.task_execution_state is before and 'CONTENT_BLOCK_UNAVAILABLE' in p.messages[-1]['content']
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row),'shared_block_ops':[
        {'op':'replace','block_id':original.shared_blocks[0].id,'text':'全组禁止改产品20cm实际宽度。'}]},'edit-shared')])
    current,=co.catalog(r.task_execution_state);assert current['revision']==2,p.messages[-1]
    _,revised,_=co.load(r.task_execution_state,ref(current))
    assert revised.items==original.items
    for index in (1,2):
        native,_=compile_saved_input(r.task_execution_state,'generate_image',{},ref(current,index))
        assert '全组禁止改产品20cm实际宽度。' in native['prompt']


@pytest.mark.asyncio
async def test_new_ids_are_host_owned_and_assembled_budget_includes_shared_titles():
    r,p,h,q=case();p.content_controls_available=True
    authored=draft();authored['items'][0]['id']='forged'
    await execute(r,p,h,q,[call(co.SAVE,{'document':authored},'forged')])
    assert not co.catalog(r.task_execution_state) and 'CONTENT_NEW_ID_HOST_OWNED' in p.messages[-1]['content']
    authored=draft();authored['shared_blocks'][0]['text']='共'*16000
    authored['items'][0]['blocks'][0]['text']='长'*16000
    await execute(r,p,h,q,[call(co.SAVE,{'document':authored},'too-large')])
    assert not co.catalog(r.task_execution_state) and 'CONTENT_PLAN_TOO_LARGE' in p.messages[-1]['content']


@pytest.mark.asyncio
async def test_two_documents_in_one_turn_have_distinct_preview_and_artifact_ids():
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.test_prompt_items_delivery import prompt_case,delivery_document
    from tests.test_content_objects import run_content_loop
    r,p,h,q=await prompt_case();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id=f'doc-{rounds}',name=co.SAVE,
            arguments_delta=json.dumps({'document':delivery_document([f'第{rounds}份完整稿']),
                'delivery_complete':rounds==2},ensure_ascii=False))])
        yield StreamChunk(finish_reason='tool_calls')
    sink,blocks,totals=await run_content_loop(r,p,h,q,model)
    assert rounds==2
    rows=co.catalog(r.task_execution_state);assert len(rows)==2
    shown=[b for b in blocks if b.get('content_artifact_id')]
    assert len(shown)==2 and len({b['content_delivery_id'] for b in shown})==2
    assert len({b['content_artifact_id'] for b in shown})==2
    assert totals.text==sink.text==''.join(b['text'] for b in shown)
    assert all(b['content_incomplete'] is False for b in shown)


@pytest.mark.asyncio
@pytest.mark.parametrize('profile',['content-blocks-v1','reference-prompts-v1'])
async def test_declared_skill_phase_and_native_image_binding_accept_blocks_without_fixed_sections(profile):
    from tests.test_skill_runtime import Source,item,state,activate
    from services.task_execution.direct_loop import image_plan_item
    r,p,h,q=case();p.content_controls_available=True
    source=Source([item('method',tools=(),task_stage={'output_profile':profile,'restriction_scope':'phase'})],body='完整写任意方案。')
    skills=state(source,turn_id=r.turn_id,platform_tool_names={'generate_image'},authorized_tool_names={'generate_image'})
    await skills.initialize();assert (await skills.activate(activate('method')))['ok']
    r.skill_runtime=skills
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'method-save')])
    row,=co.catalog(r.task_execution_state);artifact,_,_=co.load(r.task_execution_state,ref(row))
    assert artifact.image_method.profile_id==profile
    assert artifact.image_method.image_count==2
    assert co.BLOCK_TAG in artifact.validations
    native,_=compile_saved_input(r.task_execution_state,'generate_image',{},ref(row,2))
    assert image_plan_item(r.task_execution_state,set(),native)=={'artifact_id':artifact.id,'image_item_index':2}


@pytest.mark.asyncio
async def test_options_approval_rebinds_only_selected_new_revision_and_never_requires_body_changes(monkeypatch):
    from services.handlers.chat import content_tools
    from services.task_execution import request_resolution as rr,item_confirmation,content_revision
    from tests.semantic_fixtures import semantic_request
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft(),
        'confirmation':{'tool':'generate_image','wait_all':True}},'waiting')])
    row,=co.catalog(r.task_execution_state);_,original,_=co.load(r.task_execution_state,ref(row))
    q=semantic_request(q,'execute_saved',content_change='options',
        target={'kind':'content','basis':'explicit_reference','artifact_id':row['artifact_id'],'revision':1,'item_indices':[2]},
        size={'aspect_ratio':'1:1'},media={'tool':'generate_image','artifact_id':row['artifact_id'],'revision':1,'approved':[2],
            'confirmation_only':True})
    rr.freeze(r,q,{'kind':'content','basis':'explicit_reference','artifact_id':row['artifact_id'],'revision':1,'item_indices':[2]})
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(row,2)},'approve-read')])
    await execute(r,p,h,q,[call(co.SAVE,{'base':ref(row,2),'updates':[{
        'plan_id':original.items[1].id,'item':{'options':{'aspect_ratio':'1:1','resolution':'1K'}}}],
        'continue_execution':True},'approved-specs')])
    current,=co.catalog(r.task_execution_state);assert current['revision']==2,p.messages[-1]
    assert current['affected_plan_ids']==[original.items[1].id]
    assert co.load(r.task_execution_state,ref(current,2))[2].blocks==original.items[1].blocks
    directive=item_confirmation.directive(q,r)
    assert directive.artifact_id==current['artifact_id'] and directive.approved==[2]
    assert item_confirmation.check(call('generate_image',{'content_source':ref(current,2)}),r.task_execution_state,'',semantic=directive) is None
    assert item_confirmation.check(call('generate_image',{'content_source':ref(current,1)}),r.task_execution_state,'',semantic=directive) is not None
    # A provider-side rewrite cannot hitchhike on a specs-only request.
    from tests.test_task_execution_model_bridge import call as native_call
    rejected=content_revision.check_call(r,q,native_call(co.SAVE,{'base':ref(current,2),'updates':[{
        'plan_id':original.items[1].id,'item':{'block_ops':[{'op':'replace','block_id':original.items[1].blocks[0].id,'text':'不应改写'}]}}]}))
    assert rejected['code']=='CONTENT_CHANGE_SCOPE_MISMATCH'


@pytest.mark.asyncio
async def test_saved_long_plan_reports_supplier_budget_and_never_truncates_for_execution():
    from services.handlers.chat_image_request import default_chat_image_model
    from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
    limit=IMAGE_MODEL_CONFIGS[default_chat_image_model('text_to_image')]['max_prompt_length']
    r,p,h,q=case();p.content_controls_available=True
    authored={'title':'完整长稿','items':[{'title':'长方案','blocks':[{'title':'完整内容','text':'文'*(limit+1)}]}]}
    await execute(r,p,h,q,[call(co.SAVE,{'document':authored},'long-save')])
    row,=co.catalog(r.task_execution_state)
    assert row['items'][0]['image_prompt_budget']['code']=='CONTENT_IMAGE_PROMPT_TOO_LONG'
    saved=co.load(r.task_execution_state,ref(row))[2]
    assert saved.blocks[0].text==authored['items'][0]['blocks'][0]['text']
    with pytest.raises(TaskError,match='CONTENT_IMAGE_PROMPT_TOO_LONG'):
        compile_saved_input(r.task_execution_state,'generate_image',{},ref(row))
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_block_prompt_and_specs_reach_the_native_frozen_image_request():
    import hashlib
    from services.handlers.chat_image_request import freeze_image_request,verify_frozen_request
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'freeze-save')])
    row,=co.catalog(r.task_execution_state)
    native,binding=compile_saved_input(r.task_execution_state,'generate_image',{},ref(row,2))
    native.pop('references')  # Native preparation resolves this separate resource array.
    frozen=freeze_image_request(native,[],origin={'artifact_id':row['artifact_id']},max_requests=1,max_credits=300)
    verify_frozen_request(frozen)
    assert frozen['prompt']==binding['text']
    assert frozen['prompt_sha256']==hashlib.sha256(binding['text'].encode()).hexdigest()
    assert frozen['aspect_ratio']=='3:4' and frozen['resolution']=='1K'
    assert '共同限制' in frozen['prompt'] and '视觉' in frozen['prompt'] and '光效' in frozen['prompt']
    assert not any(key in frozen for key in ('blocks','plan_id','block_ids'))
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_generic_blocks_feed_existing_video_and_file_adapters_without_image_options():
    from tests.semantic_fixtures import semantic_request
    r,p,h,q=case();p.content_controls_available=True
    q=semantic_request(q,'other',deliveries=['generate_video'])
    document={'title':'脚本与文件','items':[{'title':'完整脚本','blocks':[
        {'title':'镜头内容','text':'第一段完整文字\r\n第二段完整文字。'},
        {'title':'要求','text':'保留全部内容。'}]}]}
    await execute(r,p,h,q,[call(co.SAVE,{'document':document},'script-save')])
    row,=co.catalog(r.task_execution_state)
    video,proof=compile_saved_input(r.task_execution_state,'generate_video',{},ref(row))
    code,_=compile_saved_input(r.task_execution_state,'code_execute',
        {'code':'copied = chat_source_text','description':'导出'},ref(row))
    namespace={};exec(code['code'],namespace)
    assert namespace['copied']==video['prompt']==proof['text']
    assert '第一段完整文字\r\n第二段完整文字。' in video['prompt']
    assert all(b['text'] in video['prompt'] for b in document['items'][0]['blocks'])


@pytest.mark.asyncio
async def test_durable_v1_prompt_items_resume_under_original_contract_not_new_skill_format():
    from tests.test_skill_delivery_reliability import writing_case
    from tests.test_content_objects import run_content_loop
    from services.handlers.chat.execution_engine import _build_replay_context
    from services.task_execution.content_delivery import stage_response,KEY
    r,p,h,q=await writing_case()
    original='任意格式原文，产品30cm，主体居中。\r\n全部负面限制保留。'
    old_document={'title':'旧提案','items':[{'title':'完整方案','body':original}]}
    pending={'id':'v1-original','name':co.SAVE,'arguments':json.dumps({'document':old_document},ensure_ascii=False)}
    await stage_response(r,q,p,[],0,0,'',[pending],'tool_calls',_build_replay_context)
    r.checkpoint_base[KEY].update(version=1,projection_source='prompt_items')
    async def no_model(**kwargs):
        pytest.fail('Old durable authoring must resume without rewriting or resampling')
        yield
    await run_content_loop(r,p,h,q,no_model)
    row,=co.catalog(r.task_execution_state);_,doc,item=co.load(r.task_execution_state,ref(row))
    assert doc.version==2 and co.has_complete_prompt_bodies(doc)
    assert item.body==original
    assert compile_saved_input(r.task_execution_state,'generate_image',{},ref(row))[0]['prompt']==original
    assert r.checkpoint_base[KEY]['phase']=='committed'


@pytest.mark.asyncio
async def test_revision_preview_uses_verified_base_and_waits_for_complete_operations(monkeypatch):
    from services.handlers.chat import content_tools
    from services.handlers.chat.content_stream import PromptPreview
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    r,p,h,q=case();p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':draft()},'preview-base')])
    row,=co.catalog(r.task_execution_state);_,document,_=co.load(r.task_execution_state,ref(row))
    monkeypatch.setattr(content_tools,'check_source_scope',lambda *_:None);h.db=None
    await execute(r,p,h,q,[call(content_tools.READ,{'content_source':ref(row,2)},'preview-read')])
    raw=json.dumps({'base':ref(row),'updates':[{'plan_id':document.items[1].id,'block_ops':[
        {'op':'replace','block_id':document.items[1].blocks[0].id,'text':'新正文中包含}和转义"，不破坏JSON边界。'}]}]},ensure_ascii=False)
    preview=PromptPreview(r);sink=CollectingExecutionSink();blocks=[];before=r.task_execution_state
    # An open text string ending in a literal brace is not a completed operation.
    end=raw.index('包含}')+len('包含}')
    calls={0:{'name':co.SAVE,'arguments':raw[:end]}}
    await preview.update(calls,blocks,sink,force=True)
    assert not blocks
    calls[0]['arguments']=raw
    await preview.update(calls,blocks,sink,force=True)
    assert '新正文中包含}和转义"' in blocks[0]['text']
    assert blocks[0]['content_incomplete'] and not blocks[0].get('content_artifact_id')
    assert r.task_execution_state is before and co.catalog(before)[0]['revision']==1


@pytest.mark.asyncio
async def test_fresh_model_cannot_bypass_block_contract_using_retired_markup():
    from tests.test_content_objects import run_content_loop,model_content_output
    from services.adapters.types import StreamChunk
    r,p,h,q=case()
    async def model(**kwargs):
        yield StreamChunk(content=model_content_output('旧入口',[{'title':'一','body':'不应自动登记'}]),finish_reason='stop')
    await run_content_loop(r,p,h,q,model)
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


def test_skill_authoring_tool_and_native_metadata_accept_the_same_new_profile():
    from services.tools import build_legacy_catalog
    from services.skills.chat_creation import ChatSkillCandidate
    from services.tools.argument_validation import _issues
    schema=build_legacy_catalog().require('prepare_skill_draft').to_schema()['function']['parameters']
    value={'name':'参考图方法','description':'完整图像方案方法','body':'完整方法正文。','workflow_output_profile':'content-blocks-v1'}
    assert not _issues(value,schema,image_hints=False)
    assert ChatSkillCandidate.model_validate(value).draft_content().catalog_metadata.task_stage.output_profile=='content-blocks-v1'


@pytest.mark.asyncio
async def test_complete_json_with_truncated_model_finish_cannot_save_or_replay_as_success():
    from tests.test_prompt_items_delivery import prompt_case,delivery_document,delivery_chunks
    from tests.test_content_objects import run_content_loop
    from services.task_execution.content_delivery import pending_response
    r,p,h,q=await prompt_case()
    async def model(**kwargs):
        for chunk in delivery_chunks(delivery_document(['完整JSON也不能掩盖截断状态']),finish='length'):
            yield chunk
    _,blocks,_=await run_content_loop(r,p,h,q,model)
    assert not co.catalog(r.task_execution_state)
    assert not any(b.get('content_artifact_id') for b in blocks)
    assert pending_response(r,q) is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('complete', [True, False])
def test_image_draft_does_not_invent_or_repeat_provider_output_settings(monkeypatch, complete):
    from services.task_execution import content_block_contract as contract
    monkeypatch.setattr(contract, 'authoring_format', lambda: complete)
    offer = contract.save_schema()['function']
    assert '只有用户明确指定的输出比例、像素或清晰度' in offer['description']
    assert '不自行设定2K' in offer['description']
    assert '输出规格不写入展示正文或生图提示词' in offer['description']
    assert '产品实际尺寸、比例关系和构图要求仍写入text' in offer['description']
    for example in offer['parameters']['examples']:
        assert '2K' not in str(example)
