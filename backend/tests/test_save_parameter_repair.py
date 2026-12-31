"""A rejected visible draft is repaired by metadata patches, never re-authored."""
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from services.adapters.types import StreamChunk,ToolCallDelta
from services.conversation_commands import SafePoint
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co, content_delivery as delivery
from services.task_execution import save_parameter_repair as repair
from services.task_execution.contracts import TaskError
from services.task_execution.image_reference_catalog import for_runtime
from tests.test_prompt_items_delivery import prompt_case,delivery_document,TEXTS
from tests.test_content_objects import run_content_loop,ref
from tests.content_execution_fixtures import compile_all_saved_blocks


def chunks(args):
    raw=json.dumps(args,ensure_ascii=False)
    for pos in range(0,len(raw),41):
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0,
            **({'name':co.SAVE,'id':'draft'} if pos==0 else {}),arguments_delta=raw[pos:pos+41])])
    yield StreamChunk(finish_reason='tool_calls')


def patches(runtime, *, material=None):
    value=repair.read(runtime)
    rows=[]
    if material:
        rows.append({'op':'remove','path':'/materials'})
        rows.extend({'op':'set','path':f'/document/items/{i}/materials','value':[material]} for i in range(2))
    else:
        rows=[{'op':'set','path':'/document/items/0/options','value':{'aspect_ratio':'3:4','resolution':'2K'}}]
    return {'repair':{'proposal_ref':value['proposal_ref'],'patches':rows}}


async def test_root_string_materials_repair_has_no_second_body_and_saves_first_draft_exactly():
    r,p,h,q=await prompt_case();rounds=0;events=[];first=delivery_document(TEXTS[:2]);material=None
    first['shared_blocks']=[{'text':'## 任意共用章节\n\n保留原稿，不能重写。'}]
    message=str(r.task_bootstrap.input_message_id)
    r.checkpoint_base['_request_context_v1']={'input_message_id':message,'image_reference_version':1,
        'requests':[{'message_id':message,'images':[{'name':'产品.png','reference':{'message_id':message,'content_index':1}}]}]}
    class Sink(CollectingExecutionSink):
        async def on_block(self,block):
            events.append((rounds,copy.deepcopy(block)))
            await super().on_block(block)
    async def model(**kwargs):
        nonlocal rounds,material
        rounds+=1
        offered=next(t['function'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
        if rounds==1:
            assert '顶层没有materials' in offered['description']
            material={'reference':{'image_ref':next(iter(for_runtime(r).references))},'role':'真实产品参考图','usage':'input'}
            examples=offered['parameters']['examples']
            assert any(any(it.get('materials') for it in e.get('document',{}).get('items',[])) for e in examples)
            for example in examples:Draft202012Validator(offered['parameters']).validate(example)
            args={'document':first,'materials':json.dumps([material],ensure_ascii=False)}
        else:
            assert set(offered['parameters']['properties'])=={'repair'}
            assert 'set' in offered['description'] and 'remove' in offered['description']
            assert 'purpose' in offered['description']
            invalid=patches(r,material=material)
            invalid['repair']['patches'][1].update(path='/document/items/0/blocks/0/purpose',value='input')
            assert not Draft202012Validator(offered['parameters']).is_valid(invalid)
            assert 'ContentDocument' not in offered['parameters'].get('$defs',{})
            args=patches(r,material=material)
            Draft202012Validator(offered['parameters']).validate(args)
            yield StreamChunk(content='重写全部正文',thinking_content='重新整理')
        for chunk in chunks(args):yield chunk
    sink,blocks,totals=await run_content_loop(r,p,h,q,model,sink=Sink())
    assert rounds==2 and repair.read(r,q) is None
    row,=co.catalog(r.task_execution_state);_,stored,_=co.load(r.task_execution_state,ref(row))
    for a,b in zip(first['items'],stored.items):
        assert [(v.get('title'),v['text']) for v in a['blocks']]==[(v.title,v.text) for v in b.blocks]
        assert b.materials[0].role==material['role'] and b.materials[0].usage=='input'
    assert stored.shared_blocks[0].text==first['shared_blocks'][0]['text']
    previews=[(n,b) for n,b in events if b.get('content_delivery_id') and not b.get('content_artifact_id')]
    assert previews and all(n==1 for n,b in previews)
    formal=[b for n,b in events if b.get('content_artifact_id')]
    assert len(formal)==1 and formal[0]['type']=='content_delivery_status'
    assert 'text' not in formal[0]
    from services.handlers.chat.content_stream import partial_text
    display=partial_text(json.dumps({'document':first},ensure_ascii=False),'markdown_complete_v1')
    assert display==''.join(b['chunk'] for n,b in previews if b['type']=='content_text_delta')
    assert totals.text==sink.text==display and '重写全部' not in sink.text
    assert '重新整理' not in totals.thinking
    source=[t['function'] for m in p.messages for t in m.get('tool_calls',[]) if t['function']['name']==co.SAVE]
    assert 'repair' in json.loads(source[-1]['arguments']) and 'document' not in json.loads(source[-1]['arguments'])
    receipt=r.checkpoint_base[delivery.KEY]['repair_receipt']
    assert receipt['canonical_sha256'] and receipt['source_call_id']!=receipt['repair_call_id']
    for i in (1,2):
        args,_=compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(row,i))
        assert TEXTS[i-1] in args['prompt']
        assert args['mode']=='image_to_image'
        assert args['references']==[{'message_id':message,'content_index':1,'role':material['role']}]
    h._execute_tool_calls.assert_not_awaited()


async def test_body_replacement_attempt_is_rejected_then_valid_metadata_patch_can_finish():
    r,p,h,q=await prompt_case();rounds=0;events=[]
    class Sink(CollectingExecutionSink):
        async def on_block(self,block):events.append((rounds,copy.deepcopy(block)));await super().on_block(block)
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:
            args={'document':delivery_document(TEXTS[:2])};args['document']['items'][0]['options']={'aspect_ratio':'invalid'}
        elif rounds==2:args={'document':delivery_document(['替换正文一','替换正文二'])}
        else:args=patches(r)
        for chunk in chunks(args):yield chunk
    sink,blocks,_=await run_content_loop(r,p,h,q,model,sink=Sink())
    assert rounds==3
    row,=co.catalog(r.task_execution_state);_,doc,_=co.load(r.task_execution_state,ref(row))
    assert [it.blocks[0].text for it in doc.items]==TEXTS[:2]
    assert doc.items[0].options['aspect_ratio']=='3:4' and doc.items[0].options['resolution']=='2K'
    args,_=compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(row,1))
    assert args['prompt']==TEXTS[0]
    assert args['aspect_ratio']=='3:4' and args['resolution']=='2K'
    assert '替换正文' not in sink.text
    assert all(n==1 or b.get('content_artifact_id') for n,b in events if b.get('content_delivery_id'))


async def test_failed_parameter_repairs_preserve_original_draft_and_emit_separate_failure():
    r,p,h,q=await prompt_case();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        args={'document':delivery_document(TEXTS[:2])} if rounds==1 else patches(r)
        if rounds==1:args['document']['items'][0]['options']={'aspect_ratio':'invalid'}
        else:args['repair']['patches'][0]['path']='/document/items/0/blocks/0/text'
        for chunk in chunks(args):yield chunk
    sink,blocks,_=await run_content_loop(r,p,h,q,model)
    assert rounds==3 and not co.catalog(r.task_execution_state)
    visible=[b for b in blocks if b.get('content_delivery_id')]
    assert len(visible)==2 and TEXTS[0] in visible[0]['text']
    assert ':save-status:' in visible[1]['content_delivery_id']
    assert visible[1]['content_incomplete'] and co.SAVE_FAILED_TEXT in visible[1]['text']


async def frozen():
    r,p,h,q=await prompt_case();r._content_delivery_request=q
    from services.handlers.chat.content_stream import PromptPreview
    preview=PromptPreview(r);blocks=[]
    args={'document':delivery_document(TEXTS[:2])};args['document']['items'][0]['options']={'aspect_ratio':'invalid'}
    await preview.update({0:{'name':co.SAVE,'arguments':json.dumps(args)}},blocks,CollectingExecutionSink(),force=True)
    from services.handlers.chat.execution_engine import _build_replay_context
    call={'id':'source','name':co.SAVE,'arguments':json.dumps(args)}
    await delivery.stage_response(r,q,p,blocks,0,0,'',[call],'tool_calls',_build_replay_context)
    repair.arm(r,q,blocks,co.save_schema(r)['function']['parameters'])
    delivery.finish_response(r,None,{'ok':False,'code':co.INVALID_OBJECT},request=q)
    assert repair.read(r,q)
    return r,p,h,q,blocks


async def test_patch_scope_hash_and_structure_are_verified_before_expansion():
    r,p,h,q,blocks=await frozen();args=patches(r)
    altered=copy.deepcopy(args);altered['repair']['proposal_ref']='someone-else'
    with pytest.raises(TaskError):repair.expand(r,q,altered)
    changed=copy.deepcopy(args);changed['repair']['patches'][0]['path']='/document/items'
    with pytest.raises(TaskError):repair.expand(r,q,changed)
    newer=replace(q,context_anchor=SimpleNamespace(input_message_id=str(uuid4()),base_revision=0))
    assert repair.read(r,newer) is None
    with pytest.raises(TaskError,match='UNAVAILABLE'):repair.expand(r,newer,args)
    r.checkpoint_base[delivery.KEY][repair.FIELD]['arguments']['document']['items'][0]['blocks'][0]['text']='篡改'
    with pytest.raises(TaskError,match='CHANGED'):repair.read(r,q)


async def test_commit_failure_never_promotes_or_changes_the_original_visible_body():
    r,p,h,q=await prompt_case();rounds=0;sink=CollectingExecutionSink()
    async def checkpoint(point,payload):
        if point is SafePoint.AFTER_TOOL and co.catalog(r.task_execution_state):raise RuntimeError('transaction failed')
        return {'outcome':'saved'}
    r._replay_checkpoint_callback=checkpoint
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:
            args={'document':delivery_document(TEXTS[:2])};args['document']['items'][0]['options']={'aspect_ratio':'invalid'}
        else:args=patches(r)
        for chunk in chunks(args):yield chunk
    with pytest.raises(RuntimeError,match='transaction failed'):await run_content_loop(r,p,h,q,model,sink=sink)
    assert rounds==2 and not co.catalog(r.task_execution_state) and repair.read(r,q)
    assert all(not b.get('content_artifact_id') for b in sink.blocks)
    assert TEXTS[0] in sink.text


async def test_nonempty_misplaced_metadata_cannot_be_deleted_without_a_valid_mapping():
    r,p,h,q,blocks=await frozen()
    value=r.checkpoint_base[delivery.KEY];state=value[repair.FIELD]
    state['arguments']['materials']='[{"reference":{"message_id":"original","content_index":1},"role":"原图","usage":"input"}]'
    state['source_sha256']=repair.digest(state['arguments'])
    state['removals']['/materials']='materials'
    request={'repair':{'proposal_ref':state['proposal_ref'],'patches':[{'op':'remove','path':'/materials'}]}}
    with pytest.raises(TaskError,match='MAPPING_REQUIRED'):repair.expand(r,q,request)
    state_before=copy.deepcopy(state)
    assert r.checkpoint_base[delivery.KEY][repair.FIELD]==state_before
    assert not co.catalog(r.task_execution_state)


@pytest.mark.parametrize('path',['/continue_execution','/confirmation','/document','/document/items/0','/document/items/0/blocks','/document/shared_blocks'])
async def test_parameter_repair_cannot_change_authorization_or_body_parents(path):
    r,p,h,q,_=await frozen();args=patches(r)
    args['repair']['patches'][0]['path']=path
    with pytest.raises(TaskError):repair.expand(r,q,args)
    assert not co.catalog(r.task_execution_state)


async def test_necessary_clarification_or_failure_notice_never_replaces_frozen_text():
    r,p,h,q,blocks=await frozen()
    target=CollectingExecutionSink()
    await target.on_block(copy.deepcopy(blocks[0]))
    sink=repair.RepairNoticeSink(target,r,q)
    question={'type':'text','text':'这张参考图用于哪个方案？','request_response_final':True}
    await sink.on_block(question)
    await sink.on_block(question)
    assert len(target.blocks)==2
    assert target.blocks[0]['text']==blocks[0]['text']
    assert question['content_delivery_id']!=blocks[0]['content_delivery_id']
    assert question in target.blocks


async def test_error_requiring_body_structure_changes_stops_without_rewriting_preview():
    r,p,h,q=await prompt_case();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        assert rounds==1,'An unsafe body repair must stop instead of resampling the whole draft'
        doc=delivery_document(TEXTS[:2]);doc['items'][0]['title']=''
        for chunk in chunks({'document':doc}):yield chunk
    sink,blocks,_=await run_content_loop(r,p,h,q,model)
    assert rounds==1 and not co.catalog(r.task_execution_state)
    assert TEXTS[0] in sink.text and co.SAVE_FAILED_TEXT in sink.text
    assert len([b for b in blocks if b.get('content_delivery_id')])==2
    assert repair.read(r,q)['status']=='blocked'


async def test_repair_without_a_tool_call_stops_and_checkpoints_failure_separately():
    r,p,h,q=await prompt_case();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        if rounds==1:
            doc=delivery_document(TEXTS[:2]);doc['items'][0]['options']={'aspect_ratio':'invalid'}
            for chunk in chunks({'document':doc}):yield chunk
        else:
            yield StreamChunk(content='已保存，这是重新整理的正文。')
            yield StreamChunk(finish_reason='stop')
    sink,blocks,_=await run_content_loop(r,p,h,q,model)
    assert rounds==2 and not co.catalog(r.task_execution_state)
    assert '已保存，这是重新整理的正文。' not in sink.text and TEXTS[0] in sink.text
    assert co.SAVE_FAILED_TEXT in sink.text
    assert blocks[-1]['task_status']=='partial' and r.task_execution_state is None
    assert len([b for b in blocks if b.get('content_delivery_id')])==2


async def test_next_independent_batch_is_not_bound_to_the_repaired_draft():
    r,p,h,q=await prompt_case();rounds=0
    async def model(**kwargs):
        nonlocal rounds
        rounds+=1
        offered=next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name']==co.SAVE)
        if rounds==1:
            doc=delivery_document(TEXTS[:1]);doc['items'][0]['options']={'aspect_ratio':'invalid'}
            args={'document':doc,'delivery_complete':False}
        elif rounds==2:
            args=patches(r)
        else:
            assert rounds==3 and 'document' in offered['properties'] and 'repair' not in offered['properties']
            assert repair.read(r,q) is None
            args={'document':delivery_document(TEXTS[1:2]),'delivery_complete':True}
        for chunk in chunks(args):yield chunk
    sink,blocks,_=await run_content_loop(r,p,h,q,model)
    assert rounds==3
    rows=co.catalog(r.task_execution_state)
    assert len(rows)==2
    docs=[co.load(r.task_execution_state,ref(row))[1] for row in rows]
    assert sorted(it.blocks[0].text for doc in docs for it in doc.items)==sorted(TEXTS[:2])
    formal=[b for b in blocks if b.get('content_artifact_id')]
    assert len(formal)==2 and len({b['content_delivery_id'] for b in formal})==2


@pytest.mark.parametrize('legacy', [True, False])
def test_retired_marker_only_when_removal_solves_entire_wire_error(legacy):
    parameters = {'type': 'object', 'additionalProperties': False, 'properties': {
        'document': {'type': 'object'}, 'continue_execution': {'type': 'boolean'}}}
    if legacy:
        parameters['properties']['new_content'] = {'const': True}
        parameters['allOf'] = [{'if': {'required': ['new_content']},
                                'then': {'properties': {'continue_execution': {'const': True}}}}]
    raw = {'document': {}, 'continue_execution': False, 'new_content': True}
    errors, scope = repair.validate_arguments(raw, parameters)
    assert errors and scope == ({'/new_content'}, [])
    assert raw['new_content'] is True
    for extra in ({'confirmation': True}, {'continue_execution': 'false'}, {'new_content': 'true'},
                  {'new_content': False}, {'new_content': None}):
        errors, scope = repair.validate_arguments({**raw, **extra}, parameters)
        assert errors and scope != ({'/new_content'}, [])


@pytest.mark.parametrize('key,value', [('new_content', True), ('explanation', '记录工作计划进度')])
async def test_model_explicitly_removes_only_inert_metadata(key, value):
    r,p,h,q = await prompt_case()
    original = {'document': delivery_document(TEXTS[:2]), 'continue_execution': False,
                'delivery_complete': True, key: value}
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        offered = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        if rounds == 1:
            args = original
        else:
            assert rounds == 2
            assert '/' + key in offered['description'] and co.SAVE in offered['description']
            proposal = repair.read(r, q)
            assert proposal['arguments'] == original
            args = {'repair': {'proposal_ref': proposal['proposal_ref'],
                               'patches': [{'op': 'remove', 'path': '/' + key}]}}
            validator = Draft202012Validator(offered['parameters'])
            validator.validate(args)
            for path in ('/continue_execution', '/delivery_complete', '/confirmation',
                         '/document', '/document/items/0/options', '/method_skill_id'):
                bad = copy.deepcopy(args)
                bad['repair']['patches'][0]['path'] = path
                assert not validator.is_valid(bad)
            assert repair.expand(r, q, args) == {k:v for k,v in original.items() if k != key}
        for chunk in chunks(args):
            yield chunk

    await run_content_loop(r,p,h,q,model)
    assert rounds == 2 and repair.read(r,q) is None
    row, = co.catalog(r.task_execution_state)
    _, stored, _ = co.load(r.task_execution_state, ref(row))
    assert [[b.text for b in i.blocks] for i in stored.items] == [
        [b['text'] for b in i['blocks']] for i in original['document']['items']]


@pytest.mark.parametrize('field', ['shared_blocks', 'other_unmapped_field'])
async def test_unremovable_root_field_prevents_repeating_complete_items_in_continuation(field):
    r,p,h,q = await prompt_case()
    document = delivery_document(TEXTS[:2])
    document['items'][1]['materials'] = [{'reference': {'image_ref': 'img_test_1'}, 'role': 'reference', 'usage': 'input'}]
    original = {'document': document, field: json.dumps([{'purpose': 'display', 'text': 'shared'}])}
    # A true truncation leaves the final root open. Mismatched interior
    # delimiters require model correction, not append-only completion.
    raw = json.dumps(original, ensure_ascii=False)[:-1]
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)

    rounds = 0
    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        assert rounds == 1
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, name=co.SAVE,
                                                   id='draft', arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')

    sink,_,_ = await run_content_loop(r,p,h,q,model)
    frozen = repair.read(r,q)
    assert frozen['arguments'] == original and frozen['status'] == 'blocked'
    assert not frozen['append_paths'] and repair.schema(r,q) is None
    assert not co.catalog(r.task_execution_state) and repair.failure_notice(r,q)['text'] in sink.text
    assert all(sink.text.count(text) == 1 for text in TEXTS[:2])


@pytest.mark.parametrize('change', [
    {'explanation': True}, {'continue_execution': True}, {'delivery_complete': False},
    {'base': {}}, {'message_source': {}}, {'another_unknown': 'more'},
    {'document': 'invalid'},
])
def test_plan_note_repair_cannot_hide_other_errors_or_change_execution(change):
    fields = {'document': 'object', 'base': 'object', 'message_source': 'object',
              'continue_execution': 'boolean', 'delivery_complete': 'boolean'}
    parameters = {'type': 'object', 'additionalProperties': False,
                  'properties': {k: {'type': v} for k, v in fields.items()}}
    raw = {'document': {}, 'explanation': 'note', 'delivery_complete': True,
           'continue_execution': False}
    assert repair.validate_arguments(raw, parameters)[1] == ({'/explanation'}, [])
    errors, scope = repair.validate_arguments({**raw, **change}, parameters)
    assert errors and scope != ({'/explanation'}, [])


@pytest.mark.parametrize("field", ["shared_input", "method_skill_id"])
async def test_document_metadata_moves_only_by_explicit_matching_patch(field):
    from services.handlers.chat.content_stream import PromptPreview
    from services.handlers.chat.execution_engine import _build_replay_context

    r, p, _, q = await prompt_case()
    r._content_delivery_request = q
    parameters = copy.deepcopy(co.save_schema(r)['function']['parameters'])
    value = {'image_ref': 'original', 'role': '产品图'} if field == 'shared_input' else 'method'
    parameters['properties'][field] = ({'type': 'object'} if field == 'shared_input'
                                       else {'type': 'string', 'enum': ['method', 'other']})
    if field == "shared_input":
        parameters.setdefault("required", []).append(field)
    document = delivery_document(TEXTS[:2])
    args = {'document': {**document, field: value}}
    source, target = '/document/' + field, '/' + field
    _, issues = repair.validate_arguments(args, parameters)
    assert issues == ({source, target}, [])
    call = {'name': co.SAVE, 'id': 'source', 'arguments': json.dumps(args)}
    blocks = []
    await PromptPreview(r).update({0: call}, blocks, CollectingExecutionSink(), force=True)
    await delivery.stage_response(r, q, p, blocks, 0, 0, '', [call], 'tool_calls', _build_replay_context)
    repair.arm(r, q, blocks, parameters, issues=issues)
    delivery.finish_response(r, None, {'ok': False, 'code': co.INVALID_OBJECT}, request=q)
    receipt = repair.feedback(r, q, {'ok': False, 'code': co.INVALID_OBJECT})
    assert receipt['metadata_destinations'] == {source: target}
    assert receipt['original_values'] == {target: value}
    remove = {'op': 'remove', 'path': source}
    fill = {'op': 'set', 'path': target, 'value': value}
    other = {'image_ref': 'changed'} if field == 'shared_input' else 'other'

    def expand(*ops):
        return repair.expand(r, q, {'repair': {'proposal_ref': receipt['proposal_ref'], 'patches': list(ops)}})

    for invalid in [(remove,), (fill,), (remove, dict(fill, value=other)),
                    (remove, dict(fill, path='/continue_execution')), (remove, dict(fill, path='/document/items'))]:
        with pytest.raises(TaskError):
            expand(*invalid)
    assert expand(remove, fill) == {'document': document, field: value}
    assert repair.read(r, q)['arguments'] == args
    with pytest.raises(ValueError, match='Conflicting'):
        repair._root_removals({**args, field: other}, parameters, {source})


@pytest.mark.parametrize('change', ['same', 'owner', 'input_revision', 'logical_delivery_id',
                                     'reply_source', 'phase', 'projection_source'])
def test_syntax_repair_only_returns_current_public_preview(monkeypatch, change):
    from types import SimpleNamespace
    monkeypatch.setattr(delivery, 'input_revision', lambda *_: 'current')
    preview = dict(owner='task:turn', id='public', visible_text='第一稿\n\n保留原文')
    record = dict(owner_task_id='task', input_revision='current', phase='rejected',
                  projection_source='tool', logical_delivery_id='public', calls=[{'arguments': 'private'}])
    if change in ('owner', 'reply_source'):
        preview[change] = 'other'
    elif change != 'same':
        record[change] = 'other'
    runtime = SimpleNamespace(task_id='task', turn_id='turn', checkpoint_base={
        delivery.KEY: record, '_content_preview_v1': preview})
    original = dict(tool_name=co.SAVE, code=co.INVALID_OBJECT,
                    recovery={'original_arguments_visible': False})
    result = repair.feedback(runtime, None, original)
    assert 'private' not in str(result)
    if change == 'same':
        assert result['visible_prefix'] == preview['visible_text']
        repair.verify_display(runtime, None, preview['visible_text'] + '续文')
        with pytest.raises(TaskError, match='CONTENT_REPAIR_BODY_CHANGED'):
            repair.verify_display(runtime, None, '替换原文')
    else:
        assert 'visible_prefix' not in result and '保留原文' not in str(result)
