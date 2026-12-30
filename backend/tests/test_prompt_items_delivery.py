"""Independent plans save complete bodies and use the existing image compiler."""
import json
from dataclasses import replace
from types import SimpleNamespace
import pytest
from schemas.message import TextPart, ImagePart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import content_tools
from services.task_execution import content_objects as co
from tests.content_execution_fixtures import compile_all_saved_blocks
from services.task_execution import request_resolution as rr
from services.task_execution.contracts import TaskError
from tests.semantic_fixtures import semantic_request, observed_revision
from tests.test_content_objects import case, ref, run_content_loop
from tests.test_model_directed_loop import execute
from tests.model_update_fixtures import call
from tests.test_skill_runtime import Source, item, state, activate

async def prompt_case(*, ordinary_reply=False, **context):
    r, p, h, q = case()
    p.legacy_tool_argument_fixture = not ordinary_reply
    source = Source([item('freeform-product', tools=())], body='按用户要求写产品提示词，格式自由，不直接生图。')
    skills = state(source, turn_id=r.turn_id, platform_tool_names={'generate_image'}, authorized_tool_names={'generate_image'})
    await skills.initialize()
    assert (await skills.activate(activate('freeform-product')))['ok']
    r.skill_runtime = skills
    q = replace(q, content=[TextPart(text='写两个产品提示词，各方案独立完整，先不生图'), ImagePart(name='产品.png', workspace_path='product.png')],
        context_anchor=SimpleNamespace(input_message_id=str(r.task_bootstrap.input_message_id), base_revision=0))
    return r, p, h, semantic_request(q, 'write', reference_usage='input', **context)

def delivery_document(texts):
    return {'title': '产品方案',
        'items': [{'title': f'方案{i}', 'blocks': [{'title': '完整内容', 'text': text}]} for i, text in enumerate(texts, 1)]}

def delivery_chunks(document, *, finish='tool_calls'):
    args = json.dumps({'document': document}, ensure_ascii=False)
    yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='authored-plans', name=co.SAVE, arguments_delta=args[:len(args)//2])])
    yield StreamChunk(tool_calls=[ToolCallDelta(index=0, arguments_delta=args[len(args)//2:])])
    yield StreamChunk(finish_reason=finish)

TEXTS = [
    '产品仍为米白色皮质笔记本。只替换背景。\n禁止水印，不改变扣带。',
    '# 任意标题\n## 设计\n青色封面。\n## 执行限制\n不改装订，禁止水印。',
    '| 内容 | 要求 |\n| --- | --- |\n| 封面 | 米白 |\n\n```text\n保留商品与中文标识，禁止改字。\n```\n',
    '第一段\r\n第二段：标点、emoji 🦌，空格  原样。\r\n',
    '<content-delivery>\n这是一段需要原样保留的产品示例文本。\n</content-delivery>',
    '{"visual_settings": {"color": "米白"}, "prompt": "保留本子结构"}',
]

@pytest.mark.parametrize('text', TEXTS)
async def test_plans_save_separately_without_parser_or_extra_model_and_compile_exactly(text, monkeypatch):
    r, p, h, q = await prompt_case(size={'aspect_ratio': '3:4', 'resolution': '2K'})
    def no_split(*args, **kwargs):
        raise AssertionError('Author-declared items must never enter a section parser')
    monkeypatch.setattr('services.task_execution.content_groups.index_document', no_split)
    message = str(r.task_bootstrap.input_message_id)
    r.checkpoint_base[rr.CONTEXT] = {'version': 1, 'input_message_id': message, 'requests': [
        {'message_id': message, 'root_task_id': r.task_id, 'intent': 'write', 'source_sha256': 'a'*64, 'text_excerpt': '写两个产品提示词', 'images': []}]}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    texts = [text, '第二方案：暖黄色封面。保留产品结构和参考图视角；禁止水印、变形。']
    samples = []
    async def model(**kwargs):
        samples.append(kwargs)
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        parameters = json.dumps(tool['parameters'], ensure_ascii=False)
        assert 'visual_settings' not in parameters and 'scheme_content' not in parameters
        assert tool['parameters']['properties']['continue_execution']['const'] is False
        assert all('confirmation' not in sample for sample in tool['parameters']['examples'])
        assert 'blocks' in tool['parameters']['$defs']['ContentItem']['properties']
        for chunk in delivery_chunks(delivery_document(texts)): yield chunk
    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(samples) == 1
    row, = co.catalog(r.task_execution_state)
    assert len(row['items']) == 2
    frozen = type(r.task_execution_state).model_validate_json(r.task_execution_state.model_dump_json())
    _, document, _ = co.load(frozen, ref(row))
    for index, expected in enumerate(texts, 1):
        saved = co.load(frozen, ref(row, index))[2]
        native, _ = compile_all_saved_blocks(frozen, 'generate_image', {}, ref(row, index))
        assert saved.blocks[0].text == expected
        assert native['prompt'] == expected
        assert native['aspect_ratio'] == '3:4' and native['resolution'] == '2K'
        assert native['mode'] == 'image_to_image'
        assert native['references'] == [{'message_id': message, 'content_index': 1, 'role': '原图参考'}]
    shown, = [b for b in blocks if b['type'] == 'text']
    assert 'image_confirmation_pending' not in shown
    assert shown['content_artifact_id'] and shown['text'] == co.render(document) == totals.text
    assert not any(b.get('tool_name') == co.SAVE for b in blocks)
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()

async def test_each_plan_keeps_its_own_specs_and_waiting_condition():
    r, p, h, q = await prompt_case(media={'tool': 'generate_image', 'wait_for': [2]}, size_rules=[
        {'scope': 'items', 'item_indices': [1], 'size': {'aspect_ratio': '1:1', 'resolution': '1K'}},
        {'scope': 'items', 'item_indices': [2], 'size': {'aspect_ratio': '3:4', 'resolution': '2K'}}])
    async def model(**kwargs):
        for chunk in delivery_chunks(delivery_document(TEXTS[:2])): yield chunk
    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    from services.handlers.chat.content_stream import saved_status
    shown, = [b for b in blocks if b['type'] == 'text']
    assert saved_status(shown)['image_confirmation_pending'] is True
    row, = co.catalog(r.task_execution_state)
    artifact, _, _ = co.load(r.task_execution_state, ref(row))
    record = co.ContentRecord.model_validate_json(artifact.inline_text)
    assert record.confirmation_items == (2,) and record.confirmation_tool == 'generate_image'
    for index, ratio, resolution in [(1, '1:1', '1K'), (2, '3:4', '2K')]:
        native, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row, index))
        assert native['prompt'] == TEXTS[index-1]
        assert native['aspect_ratio'] == ratio and native['resolution'] == resolution
    h._execute_tool_calls.assert_not_awaited()

async def test_plan_spec_revision_preserves_body_and_unselected_sibling():
    r, p, h, q = await prompt_case(size={'aspect_ratio': '1:1', 'resolution': '1K'})
    authored = delivery_document(TEXTS[:2])
    async def model(**kwargs):
        for chunk in delivery_chunks(authored): yield chunk
    await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    from tests.semantic_fixtures import content_followup_window
    q = content_followup_window(r,p,q,'修改第二条为3:4、2K，正文保持不变。')
    observed_revision(r, q, row)
    p.content_controls_available = True
    p.content_visible_tools = {}
    p.model_visible_tools = {}
    q = semantic_request(q, 'write', content_change='options', target={'kind': 'content', 'basis': 'explicit_reference', 'artifact_id': row['artifact_id'], 'revision': row['revision'], 'item_indices': [2]}, size={'aspect_ratio': '3:4', 'resolution': '2K'})
    await execute(r, p, h, q, [call(co.SAVE, {'base': ref(row, 2), 'updates': [
        {'item_index': 2, 'item': {'options': {'aspect_ratio': '3:4', 'resolution': '2K'}}}]}, 'revise-specs')])
    current, = co.catalog(r.task_execution_state)
    assert current['revision'] == 2, p.messages[-1]
    assert co.load(r.task_execution_state, ref(current, 2))[2].blocks[0].text == TEXTS[1]
    for index, ratio in [(1, '1:1'), (2, '3:4')]:
        native, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(current, index))
        assert native['prompt'] == TEXTS[index-1] and native['aspect_ratio'] == ratio
    with pytest.raises(TaskError, match='CONTENT_BASE_VERSION_CHANGED'):
        compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row, 2))

async def test_incomplete_plain_reply_is_not_guessed_into_executable_plans():
    r, p, h, q = await prompt_case()
    async def model(**kwargs):
        yield StreamChunk(content='方案一：未写完的原文\n方案二：另一个', finish_reason='length')
    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert not co.catalog(r.task_execution_state)
    assert blocks[-1]['content_incomplete']
    h._execute_tool_calls.assert_not_awaited()
