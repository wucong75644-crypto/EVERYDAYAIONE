import pytest
from services.task_execution import content_objects as co
from services.task_execution.content_groups import bind_group
from services.task_execution.material_binding import execution_inputs,resolved_inputs
from services.agent.image.ecommerce_planner.workflow import ImageRequestContext

A=co.MaterialReference(message_id='a',content_index=1)
B=co.MaterialReference(message_id='a',content_index=2)
def material(ref,usage='input',role='产品参考'):
    return co.Material(reference=ref,usage=usage,role=role)
def group(items):
    return co.ContentDocument(items=tuple(co.ContentItem(body='完整原文',**item) for item in items))
def bind(items):
    images=tuple(co.SourceImage(name='同名.png',reference=ref) for ref in (A,B))
    return bind_group(group(items),images,'本次要求',semantic_context=ImageRequestContext(
        reference_usage='input',materials=[material(A),material(B)]))

@pytest.mark.parametrize('submitted,expected',[
    ({},[(A,'input'),(B,'input')]),
    ({'materials':[]},[]),
    ({'materials':[material(A)]},[(A,'input')]),
    ({'materials':[material(A),material(A,'analysis','工艺核对')]},[(A,'input'),(A,'analysis')]),
    ({'materials':[material(A,'analysis'),material(B)]},[(A,'analysis'),(B,'input')]),
])
def test_explicit_set_empty_and_omission_have_distinct_authority(submitted,expected):
    doc=bind([submitted,{}])
    assert [(m.reference,m.usage) for m in doc.items[0].materials]==expected
    assert [m.reference for m in doc.items[1].materials]==[A,B]

@pytest.mark.parametrize('reverse',[False,True])
def test_analysis_never_cancels_input_and_execution_deduplicates_only_inputs(reverse):
    values=[material(A),material(A,'analysis','只分析'),material(B),material(A,'input','材质参考')]
    if reverse:values.reverse()
    doc=bind([{'materials':values}]);assert doc.items[0].materials==tuple(values)
    refs=execution_inputs(doc.items[0].materials)
    assert len(refs)==2
    a=next(v for v in refs if v['content_index']==1)
    assert '材质参考' in a['role'] and '产品参考' in a['role'] and '只分析' not in a['role']

def test_verified_alias_dedup_keeps_canvas_on_its_actual_source():
    refs=[{'workspace_path':'a','file_version':[1,2],'content_sha256':'x','role':'底图'},
          {'workspace_path':'a','file_version':[1,2],'content_sha256':'x','role':'纹理'},
          {'workspace_path':'b','file_version':[1,2],'content_sha256':'x','role':'风格'}]
    result,args=resolved_inputs(refs,{'size_requirement':{'mode':'inherit_reference','reference_index':2}})
    assert len(result)==2 and result[0]['role']=='底图；纹理'
    assert args['size_requirement']['reference_index']==1
    assert refs[0]['role']=='底图' and refs[1]['role']=='纹理'


async def test_required_image_inputs_never_silently_become_text_to_image():
    from tests.test_content_objects import registered,ref
    r,_,_,_,row=await registered()
    original=r.task_execution_state.model_dump_json()
    args,_=co.compile_input(r.task_execution_state,'generate_image',{},ref(row))
    assert args['references']
    no_image={**ref(row),'without_reference':True}
    with pytest.raises(co.TaskError,match='CONTENT_IMAGE_INPUT_REQUIRED'):
        co.compile_input(r.task_execution_state,'generate_image',{},no_image,
                         request_context=ImageRequestContext(reference_usage='input'))
    args,_=co.compile_input(r.task_execution_state,'generate_image',{},no_image,
                           request_context=ImageRequestContext(reference_usage='analysis'))
    assert args['references']==[] and args['mode']=='text_to_image'
    override={**ref(row),'image_override':[{'file_id':'actual-catalog-file'}]}
    args,_=co.compile_input(r.task_execution_state,'generate_image',{},override)
    assert args['references']==[{'file_id':'actual-catalog-file','role':'原图参考'}]
    assert r.task_execution_state.model_dump_json()==original


def test_role_aggregation_cannot_silently_truncate_saved_purposes():
    entries=[material(A,role='甲'*150),material(A,role='乙'*150)]
    with pytest.raises(co.TaskError,match='CONTENT_MATERIAL_ROLE_TOO_LONG'):
        execution_inputs(entries)
    assert entries[0].role=='甲'*150 and entries[1].role=='乙'*150


async def test_inline_edit_inherits_omitted_materials_without_losing_the_required_base(monkeypatch):
    from services.task_execution.inline_image_action import complete_transfer_materials
    ctx=ImageRequestContext(materials=[material(B)],reference_usage='input')
    monkeypatch.setattr('services.handlers.chat.content_tools.semantic_context',lambda *a:ctx)
    base=material(A,role='编辑底图')
    item=co.ContentItem(body='只改背景',materials=(base,))
    inherited=await complete_transfer_materials(item,None,None,None,provided=False,required=base)
    assert inherited.materials==(base,material(B))
    explicit=await complete_transfer_materials(item,None,None,None,provided=True,required=base)
    assert explicit.materials==(base,)


def test_frozen_unversioned_image_recipes_keep_their_original_preparation():
    import json
    from types import SimpleNamespace
    from services.task_execution.material_binding import normalization_enabled
    state=SimpleNamespace(image_binding_version=3,model_directed=True,artifacts=[SimpleNamespace(
        source_call_id='saved-call',validations=('image.direct.recipe',),inline_text=json.dumps({'normalized':{'references':[]}}))])
    assert not normalization_enabled(state,'saved-call')
    assert normalization_enabled(state,'new-call')
    state.artifacts[0].inline_text=json.dumps({'material_binding_version':1})
    assert normalization_enabled(state,'saved-call')
    state.model_directed=False
    assert not normalization_enabled(state,'new-call')


def test_native_reference_resolution_and_preparation_keep_alias_canvas_and_roles(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from PIL import Image
    from services.file_resources import file_version
    from tests.test_chat_image_request import resolver as resolver_fixture
    from services.handlers.chat_image_preparation import prepare_input
    resolver=resolver_fixture.__wrapped__(tmp_path)
    for name,dimensions in [('A.png',(600,800)),('B.png',(1600,900))]:
        Image.new('RGB',dimensions).save(resolver.files.files.resolve_safe_path(name))
    a=resolver.files.codec.issue('A.png',file_version(resolver.files.files.resolve_safe_path('A.png')))
    b=resolver.files.codec.issue('B.png',file_version(resolver.files.files.resolve_safe_path('B.png')))
    args={'mode':'image_to_image','prompt':'完整原文保持不改写','references':[
        {'resource_ref':a,'role':'底图'},{'resource_ref':a,'role':'纹理参考'},{'resource_ref':b,'role':'构图参考'}],
        'size_requirement':{'mode':'inherit_reference','reference_index':2}}
    monkeypatch.setattr(resolver,'locate_source_prompt',lambda _:None)
    monkeypatch.setattr(resolver,'size_context',lambda **kwargs:({},{'resolution':'2K'}))
    normalized,refs,size,_=prepare_input(resolver,args,scoped=None,workflow=None,
        settings=SimpleNamespace(chat_image_transparent_enabled=False),entry_checked=True)
    assert len(refs)==2 and refs[0]['role']=='底图；纹理参考'
    assert [ref['workspace_path'] for ref in refs]==['A.png','B.png']
    assert normalized['aspect_ratio']=='16:9' and normalized['prompt']==args['prompt']
    resolver.verify(refs)
    # Repeat preparation proves the same native bytes, ordering and canvas are frozen.
    again=prepare_input(resolver,args,scoped=None,workflow=None,
        settings=SimpleNamespace(chat_image_transparent_enabled=False),entry_checked=True)
    assert again[:3]==(normalized,refs,size)
    assert len(args['references'])==3 and args['size_requirement']['reference_index']==2


async def test_inline_labels_use_the_same_deduplicated_sequence_as_native_generation(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from schemas.message import ImagePart,TextPart
    from tests.test_content_objects import case
    from services.task_execution.inline_image_action import label_current_inputs
    r,_,_,q=case();q=replace(q,content=[TextPart(text='参考图一给图二换色'),ImagePart(name='A'),ImagePart(name='B')],
        context_anchor=SimpleNamespace(input_message_id=str(r.task_bootstrap.input_message_id)))
    message=str(q.context_anchor.input_message_id)
    a=co.MaterialReference(message_id=message,content_index=1)
    b=co.MaterialReference(message_id=message,content_index=2)
    alias=co.MaterialReference(resource_ref='verified-same-A')
    sources=tuple(co.SourceImage(name=name,reference=reference) for name,reference in [('A',a),('B',b)])
    monkeypatch.setattr(co,'current_source_images',lambda *args:sources)
    def resolve(selectors):
        result=[]
        for value in selectors:
            number=1 if value.get('resource_ref') else value['content_index']
            result.append({**value,'workspace_path':str(number),'file_version':[1,2,3,4], 'content_sha256':str(number)})
        return result
    monkeypatch.setattr('services.task_execution.image_resources.native_resolver',lambda *args:SimpleNamespace(resolve=resolve))
    item=co.ContentItem(body='正文保持原样',materials=(material(a),material(a,role='材质参考'),material(alias,role='配色参考'),material(b,role='编辑底图')))
    labeled=await label_current_inputs(item,None,q,None,runtime=r,edit_reference=b.model_dump(exclude_none=True))
    assert '输入图片1对应用户图1。' in labeled.body
    assert '输入图片2对应用户图2。' in labeled.body
    assert '编辑底图为输入图片2（用户图2）。' in labeled.body
    assert '输入图片3' not in labeled.body and labeled.body.endswith(item.body)
    assert labeled.materials==item.materials


def test_serialization_preserves_omission_empty_and_explicit_materials():
    import json
    implicit=co.ContentItem(body='完整原文')
    empty=co.ContentItem(body='完整原文',materials=())
    explicit=co.ContentItem(body='完整原文',materials=(material(A),))
    document=co.ContentDocument(items=(implicit,empty,explicit))
    wire=json.loads(document.model_dump_json())
    assert 'materials' not in wire['items'][0]
    assert wire['items'][1]['materials']==[]
    assert wire['items'][2]['materials'][0]['usage']=='input'
    restored=co.ContentDocument.model_validate(wire)
    bound=bind_group(restored,(co.SourceImage(name='A',reference=A),co.SourceImage(name='B',reference=B)),
        '本次要求',semantic_context=ImageRequestContext(materials=[material(B)],reference_usage='input'))
    assert bound.items[0].materials==(material(B),)
    assert bound.items[1].materials==()
    assert bound.items[2].materials==(material(A),)


def test_old_save_fingerprint_replays_without_creating_or_mutating_an_artifact():
    import copy,json
    from tests.test_content_objects import case
    from services.tools.catalog import build_capability_catalog
    from services.task_execution.reducer import digest
    r,_,_,_=case();wire={'document':{'items':[{'body':'保持旧原文'}]}}
    call={'id':'old-save','name':co.SAVE,'arguments':json.dumps(wire,ensure_ascii=False)}
    state,artifact,_,_=co.save(r,call,build_capability_catalog())
    canonical=co.SaveContent.model_validate(wire).model_dump(mode='json')
    for key in ('delivery_complete','show_content','message_source','new_content','confirmation'):
        canonical.pop(key,None)
    canonical['document']['items'][0]['materials']=[]
    binding=next(b for b in state.call_bindings if b.call_id=='old-save')
    assert binding.arguments_sha256!=digest(canonical)
    state=state.model_copy(update={'call_bindings':tuple(b.model_copy(update={'arguments_sha256':digest(canonical)})
        if b.call_id=='old-save' else b for b in state.call_bindings)})
    r.task_execution_state=state;before=state.model_dump_json()
    replay,replayed_artifact,_,_=co.save(r,call,build_capability_catalog())
    assert replay.model_dump_json()==before and replayed_artifact==artifact
    changed=copy.deepcopy(wire);changed['document']['items'][0]['body']='改写旧原文'
    with pytest.raises(co.TaskError,match='CONTENT_SAVE_CALL_CHANGED'):
        co.save(r,{**call,'arguments':json.dumps(changed)},build_capability_catalog())


def test_edit_constraints_use_native_aliases_and_never_promote_analysis():
    from types import SimpleNamespace
    from services.task_execution.material_binding import require_edit_materials
    def resolve(values):
        return [{**v,'workspace_path':'A' if v.get('file_id')=='alias-A' or v.get('content_index')==1 else 'B',
            'file_version':[1,2,3,4],'content_sha256':'verified'} for v in values]
    native=SimpleNamespace(resolve=resolve)
    required=[material(A),material(B)]
    require_edit_materials(required,resolve([{'file_id':'alias-A'},{'message_id':'a','content_index':2}]),native)
    with pytest.raises(co.TaskError,match='CONTENT_MATERIAL_SELECTION_CONFLICT'):
        require_edit_materials(required,resolve([{'message_id':'a','content_index':2}]),native)
    with pytest.raises(co.TaskError,match='CONTENT_MATERIAL_SELECTION_CONFLICT'):
        require_edit_materials([material(A,'analysis'),material(B)],resolve(execution_inputs(required)),native)
    # One image can have both purposes; analysis must not cancel its required input.
    require_edit_materials([material(A),material(A,'analysis'),material(B)],resolve(execution_inputs(required)),native)


def test_native_edit_uses_current_request_constraints_instead_of_old_task_defaults(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from schemas.message import TextPart
    from services.file_resources import file_version
    from tests.test_chat_image_request import resolver as resolver_fixture
    from tests.test_content_objects import case
    from tests.semantic_fixtures import semantic_request
    from services.handlers.chat_image_preparation import prepare_input
    resolver=resolver_fixture.__wrapped__(tmp_path)
    refs={name:co.MaterialReference(resource_ref=resolver.files.codec.issue(name,file_version(
        resolver.files.files.resolve_safe_path(name)))) for name in ('A.png','B.png')}
    r,_,_,q=case();q=semantic_request(q,'edit',materials=[
        material(refs['A.png'],'analysis').model_dump(mode='json'),material(refs['B.png']).model_dump(mode='json')])
    r._content_delivery_request=q
    resolver.owner._actor_runtime=r
    monkeypatch.setattr(resolver,'locate_source_prompt',lambda _:None)
    monkeypatch.setattr(resolver,'size_context',lambda **kwargs:({},{}))
    old=SimpleNamespace(intent='edit',request_context=ImageRequestContext(materials=[material(v) for v in refs.values()]))
    args={'mode':'image_to_image','prompt':'完整原文不改写','references':execution_inputs([material(refs['B.png'])]),
          'aspect_ratio':'1:1','size_requirement':{'mode':'explicit'}}
    actual,selected,_,_=prepare_input(resolver,args,scoped=None,workflow=old,
        settings=SimpleNamespace(chat_image_transparent_enabled=False),entry_checked=True)
    assert [v['workspace_path'] for v in selected]==['B.png'] and actual['prompt']==args['prompt']
    with pytest.raises(co.TaskError,match='CONTENT_MATERIAL_SELECTION_CONFLICT'):
        prepare_input(resolver,{**args,'references':execution_inputs([material(v) for v in refs.values()])},
            scoped=None,workflow=old,settings=SimpleNamespace(chat_image_transparent_enabled=False),entry_checked=True)
