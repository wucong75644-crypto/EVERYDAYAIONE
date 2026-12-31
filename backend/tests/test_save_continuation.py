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


@pytest.mark.parametrize('rejected', ['truncated', 'duplicate', 'invalid_metadata'])
async def test_invalid_continuation_cannot_poison_the_visible_prefix(rejected):
    r, p, h, q = await prompt_case()
    full = json.dumps({'document': delivery_document(TEXTS[:2])}, ensure_ascii=False)
    prefix = full[:full.index('不改变扣带') + 3]
    rounds = 0
    frozen = None
    sink = CollectingExecutionSink()

    async def model(**kwargs):
        nonlocal rounds, frozen
        rounds += 1
        if rounds == 1:
            raw = prefix
        else:
            wire = continuation_for(r, q)
            state = repair.read(r, q)
            if rounds == 2:
                frozen = state['display_text']
                assert frozen and sink.text == frozen
                patches = wire['continuation']['patches']
                patches[0]['value'] = '尚未通过校验的尾稿'
                if rejected == 'duplicate':
                    patches.append(patches[0])
                if rejected == 'invalid_metadata':
                    patches[1]['options'] = {'aspect_ratio': '3:4'}
            else:
                assert rounds == 3
                assert state['display_text'] == sink.text == frozen
            raw = json.dumps(wire, ensure_ascii=False)
            if rounds == 2 and rejected == 'truncated':
                raw = raw[:raw.index('青色封面') + 2]
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'draft-{rounds}',
                                                    name=co.SAVE, arguments_delta=raw)])
        yield StreamChunk(finish_reason='length' if rounds == 1 or (
            rounds == 2 and rejected == 'truncated') else 'tool_calls')

    await run_content_loop(r, p, h, q, model, sink=sink)
    assert rounds == 3
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert [item.blocks[0].text for item in doc.items] == TEXTS[:2]
    assert sink.text == co.render(doc) and sink.text.startswith(frozen)
    assert repair.read(r, q) is None
    h._execute_tool_calls.assert_not_awaited()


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


@pytest.mark.parametrize('bound_count', [None, 5])
async def test_third_item_cut_five_requested_preserves_count_scope(monkeypatch, bound_count):
    from services.task_execution import content_delivery
    from dataclasses import replace
    from schemas.message import TextPart

    r, p, h, q = await prompt_case()
    q = replace(q, content=[TextPart(text='参考这个图，做五个新品方案'), *q.content[1:]])
    monkeypatch.setattr(content_delivery, '_expected_items', lambda *_: bound_count)
    doc = delivery_document(TEXTS[:5])
    original = json.dumps({'document': doc}, ensure_ascii=False)
    prefix = original[:original.index('保留商品') + 2]
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        assert rounds <= 2
        if rounds == 1:
            raw = prefix
        else:
            receipt = repair.feedback(r, q, {})
            assert len(receipt['frozen_items']) == 3
            assert receipt.get('remaining_items') == bound_count
            assert '不是目标数量' in receipt['message'] and '不是content_ref' in receipt['message']
            assert '新增方案用/document/items' in receipt['continuation_rules']
            assert '不能放在补丁外层' in receipt['continuation_rules']
            raw = json.dumps({'continuation': {'proposal_ref': receipt['proposal_ref'], 'patches': [
                {'op': 'append', 'path': '/document/items/2/blocks/0/text',
                 'value': TEXTS[2][TEXTS[2].index('保留商品')+2:]},
                {'op': 'append', 'path': '/document/items', 'value': doc['items'][3:]},
            ]}}, ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'draft-{rounds}',
                                                    name=co.SAVE, arguments_delta=raw)])
        yield StreamChunk(finish_reason='length' if rounds == 1 else 'tool_calls')

    sink, _, _ = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, saved, _ = co.load(r.task_execution_state, ref(row))
    assert [item.blocks[0].text for item in saved.items] == TEXTS[:5]
    assert sink.text == co.render(saved)


def test_append_single_missing_purpose_validates_complete_item_without_echo(monkeypatch):
    from services.task_execution.content_block_contract import _reference_draft_tool, save_schema
    from services.task_execution.reference_prompt_format import FormatArgumentsError

    schema = _reference_draft_tool(save_schema(), 'img_one')['function']['parameters']
    display = {'purpose': 'display', 'text': '不可回显的详细正文' * 100}
    execution = {'purpose': 'input', 'text': '完整执行提示'}
    original = {'shared_input': {'image_ref': 'img_one', 'role': '商品'},
                'document': {'items': [{'blocks': [display, execution]} for _ in range(2)]
                                     + [{'blocks': [display]}]}}
    raw = json.dumps(original, ensure_ascii=False)
    raw = raw[:raw.rindex(display['text']) + len(display['text'])]
    state = dict(status='ready', kind='continuation', arguments=original, raw_arguments=raw,
                 original_parameters=schema, proposal_ref='proposal_example', paths={}, removals={},
                 append_paths=repair._append_paths(original, schema, raw))
    monkeypatch.setattr(repair, 'read', lambda *_: state)
    progress = repair._block_progress(state, original)
    assert progress[0]['missing_purposes'] == []
    assert progress[2]['present_purposes'] == ['display']
    assert progress[2]['missing_purposes'] == ['input']
    path = '/document/items/2/blocks'
    patches = [{'op': 'append', 'path': path + '/0/text', 'value': '末段补完。'}]
    wire = {'continuation': {'proposal_ref': state['proposal_ref'], 'patches': patches}}
    with pytest.raises(FormatArgumentsError) as failure:
        repair.expand(None, None, wire)
    issue = failure.value.issues[0]
    assert '不可回显' not in str(failure.value.issues)
    assert issue['path'] == '$.document.items[2].blocks'
    assert path in issue['reason'] and 'input' in issue['reason']
    patches.append({'op': 'append', 'path': path, 'value': [execution]})
    expanded = repair.expand(None, None, wire)
    assert expanded['document']['items'][2]['blocks'][-1] == execution
    assert len(original['document']['items'][2]['blocks']) == 1


async def test_trailing_closer_requires_explicit_repair_without_changing_the_visible_draft():
    r, p, h, q = await prompt_case()
    full = json.dumps({'document': delivery_document(TEXTS[:2])}, ensure_ascii=False)
    raw = full + '  }'
    replies = [raw]
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds > 1:
            assert rounds == 2
            state = repair.read(r, q)
            assert state['kind'] == 'trailing_closers'
            assert not co.catalog(r.task_execution_state)
            result = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role'] == 'tool'))
            issue, = result['issues']
            assert issue['kind'] == 'unexpected_closing_token'
            assert issue['character_offset'] == len(raw) - 1
            assert issue['actual_token'] == '}'
            assert result['recovery']['action'] == 'repair_parameters'
            assert '未闭合' not in result['message'] and '重交完整' not in str(issue)
            schema = next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
            validator = Draft202012Validator(schema)
            body = {'proposal_ref': result['proposal_ref'], 'discard_trailing_closers': True}
            assert validator.is_valid({'repair': body})
            assert not validator.is_valid(json.loads(full))
            for change in ({'proposal_ref': 'stale'}, {'discard_trailing_closers': False},
                           {'discard_trailing_closers': 1}, {'text': 'replacement'}, {'patches': []}):
                assert not validator.is_valid({'repair': {**body, **change}})
            assert not validator.is_valid({'repair': {'proposal_ref': body['proposal_ref']}})
            replies.append(json.dumps({'repair': body}))
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'draft{rounds}', name=co.SAVE,
                                                    arguments_delta=replies[-1])])
        yield StreamChunk(finish_reason='tool_calls')

    sink, _, _ = await run_content_loop(r, p, h, q, model)
    assert rounds == 2
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert sink.text == co.render(doc)
    calls = [c['function']['arguments'] for m in p.messages for c in m.get('tool_calls', [])]
    assert calls == replies


@pytest.mark.parametrize('raw', [
    '{"x":1}{}', '{"x":1} ] {}', '{"x":1}x', '{"x":1,"x":2}}',
    '{"x":1e900}}', '{"x":NaN}}', '[]}', 'true]', '}}', '{"x":[1}',
])
def test_suffix_repair_requires_one_strict_complete_object(raw):
    from services.tools.argument_validation import decode_tool_arguments, object_before_trailing_closers
    with pytest.raises((ValueError, json.JSONDecodeError)):
        decode_tool_arguments(raw)
    try:
        json.loads(raw)
    except json.JSONDecodeError as error:
        assert object_before_trailing_closers(raw, error) is None
    else:
        pytest.fail('expected a malformed proposal')


@pytest.mark.parametrize('raw, truncated', [
    ('{"a":1 tru', False), ('{"a":true e', False), ('{"a":1.2.', False),
    ('{"a":"原稿" "unfinished', False), ('{"a":1.2e', True), ('{"a":"foo' + chr(92), True),
    ('{"a":-1.', True), ('{"a":false -', False), ('{"a":1e+2E', False),
    ('{"a":[1}', False), ('{"a":1,}', False), ('{"a":"值"}]', False),
    ('{"a":"值"}tru', False), ('{"a":"值"}"partial', False), ('{"a":1 "b":2}', False),
    ('{"a":"值}][', True), ('{"a": [1,', True), ('{"a":tru', True),
    ('{"a":1e-', True), ('{"a":"\\u12', True), ('{"a":"\\uZZ', False),
])
def test_only_truncated_json_can_enter_continuation(raw, truncated):
    from services.tools.argument_validation import is_json_truncation
    with pytest.raises(json.JSONDecodeError) as captured:
        json.loads(raw)
    assert is_json_truncation(raw, captured.value) is truncated


async def test_invalid_invisible_last_item_only_offers_append_of_remaining_items():
    r, p, h, q = await prompt_case()
    first, second = delivery_document(TEXTS[:2])['items']
    draft = json.dumps({'document': {'items': [first, {'items': [second]}]}}, ensure_ascii=False)
    malformed = draft[:-3] + '}}'
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        raw = malformed
        if rounds > 1:
            assert rounds == 2
            state = repair.read(r, q)
            assert state['items_only']
            assert state['arguments'] == {'document': {'items': [first]}}
            schema = repair.schema(r, q)
            validate = Draft202012Validator(schema).is_valid
            args = {'continuation': state['proposal_ref'], 'items': [second]}
            assert validate(args)
            from services.task_execution.reference_prompt_format import FormatArgumentsError
            with pytest.raises(FormatArgumentsError) as rejected:
                repair.expand(r, q, {**args, 'continuation': 'stale'})
            assert rejected.value.issues[0]['path'] == '$.continuation'
            for forbidden in ({'items': []}, {'continuation': 'stale'}, {'continue_execution': True},
                              {'patches': []}, {'shared_input': {}}, {'options': {}}):
                assert not validate({**args, **forbidden})
            raw = json.dumps(args, ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='draft', name=co.SAVE, arguments_delta=raw)])
        yield StreamChunk(finish_reason='tool_calls')

    await run_content_loop(r, p, h, q, model)
    assert rounds == 2
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert [it.blocks[0].text for it in doc.items] == TEXTS[:2]
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('variant', ['valid_tail', 'duplicate', 'nonfinite', 'revision',
                                     'changed_preview', 'displayed_tail', 'extra_field', 'trailing'])
def test_ambiguous_or_visible_item_is_never_discarded(variant):
    item = {'type': 'object', 'required': ['blocks'], 'additionalProperties': False,
            'properties': {'blocks': {'type': 'array'}}}
    schema = {'type': 'object', 'properties': {'document': {'type': 'object', 'properties': {
        'items': {'type': 'array', 'items': item}}}}}
    first = '{"blocks":[{"text":"one"}]}'
    last = '{"items":[]}'
    root = '{"document":{"items":['
    visible = 'one'
    if variant == 'valid_tail':
        last = '{"blocks":[]}'
    elif variant == 'duplicate':
        first = '{"blocks":[],"blocks":[{"text":"one"}]}'
    elif variant == 'nonfinite':
        last = '{"bad":NaN}'
    elif variant == 'revision':
        root = '{"base":{},' + root[1:]
    elif variant == 'changed_preview':
        visible = 'different'
    elif variant == 'displayed_tail':
        last = '{"unknown":1,"blocks":[{"text":"two"}]}'
    elif variant == 'extra_field':
        last += ',"unexpected":true'
    raw = root + first + ',' + last + '}}' + ('[]' if variant == 'trailing' else '')
    with pytest.raises(json.JSONDecodeError) as error:
        json.loads(raw)
    assert repair._complete_items(raw, error.value, schema, visible, 'markdown_complete_v1') is None
