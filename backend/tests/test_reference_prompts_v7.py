"""Verify actual chat adapter inputs with a scripted model; no image or provider IO."""
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pytest

from core.config import get_settings
from schemas.message import ImagePart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import execution_engine as engine
from services.prompt_builder.layers.static_layer import render_static_system
from services.skills.resolver import SkillResolver
from services.skills.selection import SkillSelection
from services.task_execution import content_objects as co
from services.task_execution.image_reference_catalog import for_runtime
from services.tools import build_legacy_catalog
from tests.test_chat_input_facts import fresh_host
from tests.test_content_objects import ref
from tests.test_reference_prompts_v6 import KEY, read_skill
from tests.test_skill_delivery_reliability import reference_document
from tests.test_skill_resolver import candidate, context
from tests.test_skill_runtime import Source
from tests.tool_runtime_support import sampled_attempt


def test_v7_applies_only_to_smart_chat():
    skill = read_skill('v7')
    skill.catalog_metadata.require_writable_scope()
    item = candidate(skill_key=KEY, revision=skill.revision, description=skill.summary,
                     catalog_metadata=skill.catalog_metadata)
    for mode in ('image-i2i', 'image-t2i', 'image-ecom', 'video'):
        assert not SkillResolver().select(context(task_mode=mode), [item])
    assert not SkillResolver().select(context(enabled_feature_flags=set()), [item])
    instructions = render_static_system()
    assert '先调用 activate_skill 激活' in instructions and 'read_skill_asset' in instructions
    assert '普通工具能完成的任务不必激活' not in instructions
    assert '明确适用时先激活并读取完整正文' in instructions
    assert '无适用方法且目标、必要输入明确并已获准时直接推进' in instructions
    assert '本条消息有平台核实的明确授权' in skill.body


@pytest.mark.asyncio
@pytest.mark.parametrize('manual,count', [(True, 5), (False, 6)])
@pytest.mark.parametrize('revision', ['v6', 'v7'])
async def test_complete_skill_body_before_saving(monkeypatch, manual, count, revision):
    await prepare_drafts(monkeypatch, manual, count, revision=revision)


async def prepare_drafts(monkeypatch, manual, count, *, return_host=False, repair_missing=False,
                         misplaced=False, uniform=None, duplicate=False, revision='v7', truncated=False):
    skill = read_skill(revision)
    item = candidate(skill_key=KEY, revision=skill.revision, description=skill.summary,
                     catalog_metadata=skill.catalog_metadata)
    source = Source(SkillResolver().select(context(), [item]))
    source.load.side_effect = None
    source.load.return_value = skill
    runtime, prepared, handler, request, row = fresh_host(f'请写{count}套参考图提示词，先看稿')
    request = replace(request, content=[*request.content, ImagePart(name='商品.png', workspace_path='product.png')])
    image = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='商品.png', reference=image)]
    if manual:
        request = replace(request, selected_skill=SkillSelection(skill_id=KEY, revision=revision))

    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=False, intent_router_enabled=False,
        skill_catalog_enabled=True, skill_runtime_enabled=True, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    prepared.stream_kwargs = {}
    prepared.core_tools.append(build_legacy_catalog().require("generate_image").to_schema())
    prepared.execution_context = replace(prepared.execution_context,
        feature_flags={**prepared.execution_context.feature_flags, 'chat_image_async_enabled': True})
    saved = []
    original = co.save

    def save(*args, **kwargs):
        result = original(*args, **kwargs)
        saved.append(result[0])
        return result

    monkeypatch.setattr(co, 'save', save)
    emitted = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        tools = {t['function']['name']: t['function'] for t in kwargs['tools']}
        messages = [m['content'] for m in kwargs['messages']
                    if m.get('role') == 'system' and isinstance(m.get('content'), str)]
        if not manual and not emitted:
            assert not any(skill.body in text for text in messages)
            assert KEY in json.dumps(tools['activate_skill'])
            name, args = 'activate_skill', {'skill_id': KEY}
        elif truncated and co.SAVE in emitted:
            from services.task_execution.save_parameter_repair import read
            assert emitted.count(co.SAVE) == 1
            frozen = read(runtime, request)
            assert frozen['kind'] == 'continuation'
            assert 'shared_blocks' not in frozen['arguments']['document']
            assert len(frozen['arguments']['document']['items']) == count
            name = co.SAVE
            args = {'continuation': {'proposal_ref': frozen['proposal_ref'], 'patches': [
                {'op': 'append', 'path': f'/document/items/{count - 1}/blocks/1/text',
                 'value': '禁止变形、禁止水印。'},
                {'op': 'set', 'path': '/shared_input',
                 'value': {**for_runtime(runtime).encode(image), 'role': '商品参考图'}},
            ]}}
        elif uniform and co.SAVE in emitted:
            from services.task_execution import save_parameter_repair as repair
            from services.task_execution.contracts import TaskError
            name = co.SAVE
            receipt = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m.get('role') == 'tool'))
            assert receipt['code'] == 'CONTENT_OBJECT_INVALID'
            assert '同时有 display' in tools[name]['description']
            assert '负面提示词及实际执行限制都应为 input' in receipt['message']
            assert receipt['message'] in tools[name]['description']
            assert [row['item'] for row in receipt['purpose_items']] == [1, 2]
            assert set(receipt['allowed_repairs']) == {
                f'/document/items/{i}/blocks/{j}/purpose' for i in range(2) for j in range(2)}
            patches = []
            for row in receipt['purpose_items']:
                for block in row['blocks']:
                    desired = 'display' if '设计说明' in block['preview'] else 'input'
                    if desired != block['purpose']:
                        path = f"/document/items/{row['item']-1}/blocks/{block['index']}/purpose"
                        patches.append({'op': 'set', 'path': path, 'value': desired})
            for invalid in (patches[:1], [{**patches[0], 'path': '/document/items/0/blocks/0/text'}],
                            [{**patches[0], 'path': '/document/items/2/blocks/0/purpose'}]):
                with pytest.raises(TaskError):
                    repair.expand(runtime, request, {'repair': {'proposal_ref': receipt['proposal_ref'],
                                                                'patches': invalid}})
            args = {'repair': {'proposal_ref': receipt['proposal_ref'], 'patches': patches}}
        elif (repair_missing or misplaced) and co.SAVE in emitted:
            from services.task_execution.save_parameter_repair import read
            name = co.SAVE
            assert set(tools[name]['parameters']['properties']) == {'repair'}
            frozen = read(runtime, request)
            assert set(frozen['paths']) == {'/shared_input'}
            args = {'repair': {'proposal_ref': frozen['proposal_ref'], 'patches': [{
                'op': 'set', 'path': '/shared_input',
                'value': {**for_runtime(runtime).encode(image), 'role': '商品参考图'}}]}}
            if misplaced:
                from services.task_execution import save_parameter_repair as repair
                from services.task_execution.contracts import TaskError
                receipt = json.loads(next(m['content'] for m in reversed(kwargs['messages'])
                                          if m.get('role') == 'tool'))
                assert receipt['code'] == 'CONTENT_OBJECT_INVALID'
                assert receipt['recovery']['action'] == 'repair_parameters'
                assert {i['path'] for i in receipt['issues']} == {
                    '$.shared_input', '$.document.items[0].shared_input'}
                assert receipt['proposal_ref'] == frozen['proposal_ref']
                assert receipt['parameters'] == tools[name]['parameters']
                source = '/document/items/0/shared_input'
                assert set(receipt['allowed_repairs']) == {source, '/shared_input'}
                remove = {'op': 'remove', 'path': source}
                assert receipt['metadata_destinations'] == {source: '/shared_input'}
                target = {'op': 'set', 'path': '/shared_input', 'value': receipt['original_values']['/shared_input']}
                for invalid in ([remove], [target],
                                [remove, {**target, 'value': {**target['value'], 'role': '替代用途'}}],
                                [remove, {**target, 'path': '/confirmation'}],
                                [remove, {**target, 'path': '/document/items/0/blocks'}]):
                    with pytest.raises(TaskError):
                        repair.expand(runtime, request, {'repair': {'proposal_ref': receipt['proposal_ref'],
                                                                    'patches': invalid}})
                args = {'repair': {'proposal_ref': receipt['proposal_ref'], 'patches': [remove, target]}}
        elif not saved:
            assert sum(text.count(skill.body) for text in messages) == 1
            body = next(text for text in messages if skill.body in text)
            assert revision in body and ('用户已明确选择' if manual else '由模型自动加载') in body
            assert 'generate_image' not in tools
            schema = tools[co.SAVE]['parameters']
            assert set(schema['properties']) == {'document', 'shared_input'}
            assert '上传图可见不等于已绑定' not in tools[co.SAVE]['description']
            assert '## 负面提示词' in tools[co.SAVE]['description']
            assert all('document.items[].materials' not in msg and '图片素材填写' not in msg
                       and '素材项的reference必须' not in msg for msg in messages)
            doc = reference_document(count)
            doc.pop('title')
            doc['shared_blocks'] = [{'purpose': 'display', 'text': '# 参考图判断\n真实参考图的材质和构图。'}]
            for entry in doc['items']:
                entry['blocks'] = [dict(purpose='display', text='# ' + entry.pop('title') + '\n设计说明'),
                                   dict(purpose='input', text=entry['blocks'][0]['text'])]
            name = co.SAVE
            args = dict(document=doc, shared_input={**for_runtime(runtime).encode(image), 'role': '商品参考图'})
            if truncated:
                doc.pop('shared_blocks')
                raw = json.dumps({'document': doc}, ensure_ascii=False)
                emitted.append(name)
                yield StreamChunk(attempt_context=attempt, finish_reason='length', tool_calls=[
                    ToolCallDelta(index=0, id='draft', name=name,
                                  arguments_delta=raw[:raw.rindex('禁止变形、禁止水印。')])])
                return
            if uniform:
                for item in doc['items'][:2]:
                    for block in item['blocks']:
                        block['purpose'] = uniform
            if duplicate:
                for item in doc['items']:
                    item['materials'] = [dict(reference=for_runtime(runtime).encode(image),
                                              role='商品参考图', usage='input')]
            if misplaced:
                nested = doc['items'][0]['shared_input'] = args.pop('shared_input')
                if misplaced == 'item_conflict':
                    doc['items'][1]['shared_input'] = {**nested, 'role': '其他用途'}
                elif misplaced == 'root_conflict':
                    args['shared_input'] = {**nested, 'role': '其他用途'}
                elif misplaced == 'stale':
                    nested['image_ref'] = 'img_stale'
            if repair_missing:
                args.pop('shared_input')
        else:
            yield StreamChunk(attempt_context=attempt, content='已保存。', finish_reason='stop')
            return
        assert name in tools
        emitted.append(name)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=f'call-{len(emitted)}', name=name, arguments_delta=json.dumps(args))])

    prepared.adapter.stream_chat = model
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    source.load.assert_awaited_once()
    if misplaced in ('item_conflict', 'root_conflict', 'stale'):
        from services.task_execution import save_parameter_repair as repair
        assert emitted == [co.SAVE] and not saved
        assert repair.read(runtime, request)['status'] == 'blocked'
        assert repair.schema(runtime, request) is None
        handler._execute_tool_calls.assert_not_awaited()
        return
    assert emitted == ([] if manual else ['activate_skill']) + [co.SAVE] * (2 if repair_missing or misplaced or uniform or truncated else 1)
    state, = saved
    entry, = co.catalog(state)
    assert len(entry['items']) == count
    artifact, _, _ = co.load(state, ref(entry))
    assert co.ContentRecord.model_validate_json(artifact.inline_text).confirmation_items == tuple(range(1, count+1))
    for index in range(1, count + 1):
        native, _ = co.compile_input(state, 'generate_image', {}, ref(entry, index))
        assert f'主题{index}：' in native['prompt'] and '负面限制：禁止变形、禁止水印。' in native['prompt']
        assert '设计说明' not in native['prompt'] and '参考图判断' not in native['prompt']
        assert native['references'] == [{**image, 'role': '商品参考图'}]
    assert runtime.skill_runtime.resident[KEY].body_sha256 == skill.body_sha256
    assert not state.operations
    handler._execute_tool_calls.assert_not_awaited()
    return (runtime, prepared, handler, request, state) if return_host else state


@pytest.mark.asyncio
async def test_third_revision_preserves_other_drafts_and_bindings(monkeypatch):
    from services.handlers.chat import content_tools
    from tests.test_content_objects import case, execute, call

    r, first, h, q, state = await prepare_drafts(monkeypatch, True, 5, return_host=True)
    next_turn, p, _, _ = case()
    r.turn_id = next_turn.turn_id
    p.execution_context = first.execution_context
    p.content_controls_available = True
    r.task_execution_state = state
    entry, = co.catalog(state)
    _, before, plan = co.load(state, ref(entry, 3))
    monkeypatch.setattr(content_tools, '_check_identity', lambda *_: None)
    h.db = object()
    await execute(r, p, h, q, [call(content_tools.READ, {'content_source': ref(entry, 3)}, 'read-3')])
    reply = json.loads(p.messages[-1]['content'])
    assert reply['ok'], reply
    text = '主题3：淡紫色花园。保留产品原貌。负面限制：禁止变形、禁止水印。'
    await execute(r, p, h, q, [call(co.SAVE, {'base': ref(entry, 3), 'updates': [{
        'plan_id': plan.id, 'item': {'block_ops': [{'op': 'replace', 'block_id': plan.blocks[1].id,
                                                     'text': text}]}}]}, 'edit-3')])
    receipt = json.loads(p.messages[-1]['content'])
    assert receipt['ok'], receipt
    assert [item['item_index'] for item in receipt['object']['items'] if item.get('changed_in_revision')] == [3]
    current, = co.catalog(r.task_execution_state)
    assert current['revision'] == 2
    _, after, changed = co.load(r.task_execution_state, ref(current, 3))
    assert after.items[:2] + after.items[3:] == before.items[:2] + before.items[3:]
    assert changed.materials == plan.materials and changed.blocks[0] == plan.blocks[0]
    assert all(item['awaiting_confirmation'] for item in current['items'])
    native, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, ref(current, 3))
    assert native['prompt'] == text


@pytest.mark.asyncio
async def test_truncated_fifth_item_without_shared_display_can_finish_with_shared_input(monkeypatch):
    await prepare_drafts(monkeypatch, True, 5, truncated=True)


@pytest.mark.asyncio
async def test_repair_only_missing_shared_input(monkeypatch):
    await prepare_drafts(monkeypatch, True, 5, repair_missing=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('manual,count', [(True, 1), (False, 2)])
async def test_misplaced_shared_input_returns_error_and_patch_to_next_model_round(monkeypatch, manual, count):
    await prepare_drafts(monkeypatch, manual, count, misplaced=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict', ['item_conflict', 'root_conflict', 'stale'])
async def test_conflicting_or_stale_metadata_cannot_be_promoted(monkeypatch, conflict):
    await prepare_drafts(monkeypatch, True, 2, misplaced=conflict)


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose', ['display', 'input'])
async def test_model_relabels_only_incomplete_items(monkeypatch, purpose):
    await prepare_drafts(monkeypatch, True, 3, uniform=purpose)


def test_reference_draft_contract_is_enforced_by_wire_and_native_decoders():
    from copy import deepcopy
    from jsonschema import Draft202012Validator
    from services.task_execution.content_block_contract import _reference_draft_tool, save_schema
    from services.task_execution.reference_prompt_format import FormatArgumentsError, decode_save
    from services.task_execution.save_parameter_repair import validate_arguments

    original = save_schema()
    schema = _reference_draft_tool(original, 'img_one')['function']['parameters']
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    display = {'purpose': 'display', 'text': '说明'}
    prompt = {'purpose': 'input', 'text': '照相机，禁止变形'}
    valid = {'shared_input': {'image_ref': 'img_one', 'role': '商品'},
             'document': {'shared_blocks': [display], 'items': [{'blocks': [display, prompt]}]}}
    assert validator.is_valid(valid) and not validate_arguments(valid, schema)[0]
    for damaged in [
        {**valid, 'text': 'null'},
        {**valid, 'shared_input': {'image_ref': 'img_stale', 'role': '商品'}},
        {**valid, 'document': {**valid['document'], 'shared_blocks': [prompt]}},
        {**valid, 'document': {**valid['document'], 'items': [{'blocks': [display, display]}]}},
        {**valid, 'document': {**valid['document'], 'items': [{'blocks': [prompt, prompt]}]}},
    ]:
        assert not validator.is_valid(damaged) and validate_arguments(damaged, schema)[0]
    for blocks in ([display], [display, {**display, 'text': '  '}], [display, {**display, 'purpose': 'other'}],
                   [display, {**display, 'id': 'bound'}]):
        damaged = deepcopy(valid)
        damaged['document']['items'][0]['blocks'] = blocks
        issues, (_, blocked) = validate_arguments(damaged, schema)
        assert issues and blocked
    legacy = {'document': reference_document(2), 'confirmation': {'tool': 'generate_image', 'wait_all': True}}
    assert decode_save(deepcopy(legacy), None) == legacy
    assert 'text' in original['function']['parameters']['properties']
    conflict = deepcopy(valid)
    conflict['document']['items'][0]['materials'] = []
    with pytest.raises(FormatArgumentsError):
        decode_save(conflict, None)


@pytest.mark.asyncio
async def test_compat_duplicate_materials_in_automatic_drafts(monkeypatch):
    await prepare_drafts(monkeypatch, False, 5, duplicate=True)


@pytest.mark.parametrize('conflict', [
    {'reference': {'image_ref': 'other'}}, {'role': '风格'}, {'usage': 'analysis'},
    {'extra': 1},
])
def test_duplicate_materials_conflicts_are_not_overwritten(conflict):
    from services.task_execution.content_block_contract import _reference_draft_tool, save_schema
    from services.task_execution.reference_prompt_format import FormatArgumentsError, decode_save
    from services.task_execution.save_parameter_repair import validate_arguments
    schema = _reference_draft_tool(save_schema(), 'img_one')['function']['parameters']
    material = {'reference': {'image_ref': 'img_one'}, 'role': '商品', 'usage': 'input'}
    display = {'purpose': 'display', 'text': '说明'}
    prompt = {'purpose': 'input', 'text': '照相机，禁止变形'}
    item = {'blocks': [display, prompt], 'materials': [material]}
    draft = {'shared_input': {'image_ref': 'img_one', 'role': '商品'},
             'document': {'shared_blocks': [display], 'items': [item]}}
    assert not validate_arguments(draft, schema)[0]
    assert item['materials'] == [material]
    item['materials'] = [{**material, **conflict}]
    assert validate_arguments(draft, schema)[0]
    with pytest.raises(FormatArgumentsError):
        decode_save(draft, None)
