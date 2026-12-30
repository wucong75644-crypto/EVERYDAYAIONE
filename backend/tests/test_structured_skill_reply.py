"""Strict Skill drafts cross the existing stream, artifact and execution boundaries."""
import json
from types import SimpleNamespace

import pytest

from services.adapters.types import StreamChunk
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from services.task_execution.contracts import TaskError
from services.task_execution.structured_skill_reply import SkillDraft, response_format
from tests.test_content_objects import ref, run_content_loop
from tests.test_prompt_items_delivery import prompt_case


def block(text, purpose='input'):
    return {'markdown': text, 'purpose': purpose}


def track_turn(monkeypatch, prepared, handler):
    from unittest.mock import Mock
    from services.tools import catalog
    from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
    from services.handlers.chat.stream_setup import _prepare_permission_and_tools

    prepared.permission, prepared.core_tools = _prepare_permission_and_tools(
        'auto', handler.org_id, True, execution_context=prepared.execution_context, names_only=True,
    )
    build = Mock(wraps=catalog.build_specs)
    monkeypatch.setattr(catalog, 'build_specs', build)
    adapter = DashScopeChatAdapter('offline', prepared.adapter.model_id)
    return adapter, build


async def test_strict_draft_streams_and_saves_the_same_markdown(monkeypatch):
    runtime, prepared, handler, request = await prompt_case(ordinary_reply=True, size={'aspect_ratio': '3:4'})
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    sink = CollectingExecutionSink()
    texts = ['只展示的判断。', '# 方案一', '正向提示词，包含引号 " 与转义 \\ 😀。', '# 方案二\n\n第二个提示词。']
    draft = {'shared_blocks': [block(texts[0], 'display')], 'items': [
        {'blocks': [block(texts[1], 'display'), block(texts[2])]},
        {'blocks': [block(texts[3])]},
    ]}
    expected = '\n\n'.join(texts)
    adapter, build = track_turn(monkeypatch, prepared, handler)

    async def model(**kwargs):
        assert kwargs['response_format']['json_schema']['strict'] is True
        body = adapter._request_body(stream=True, **kwargs)
        assert 'tools' not in body and body['response_format'] == kwargs['response_format']
        assert build.call_count == 1
        schema = kwargs['response_format']['json_schema']['schema']
        item_properties = schema['properties']['items']['items']['properties']
        assert not {'materials', 'options'} & item_properties.keys()
        assert not kwargs['tools'] and kwargs['enable_builtin_tools'] is False
        context = json.dumps(kwargs['messages'], ensure_ascii=False)
        assert '调用 deactivate_skill' not in context and '调用 read_skill_asset' not in context
        assert '按用户要求写产品提示词' in context
        for char in json.dumps(draft, ensure_ascii=True):
            yield StreamChunk(content=char)
        assert sink.text == expected
        assert not co.catalog(runtime.task_execution_state)
        yield StreamChunk(finish_reason='stop')

    _, blocks, totals = await run_content_loop(runtime, prepared, handler, request, model, sink=sink)
    row, = co.catalog(runtime.task_execution_state)
    _, document, first = co.load(runtime.task_execution_state, ref(row))
    assert co.render(document) == sink.text == totals.text == expected
    assert len(document.items) == 2 and blocks[-1]['content_artifact_id'] == row['artifact_id']
    assert row['shared_blocks'][0]['purpose'] == 'display'
    assert row['items'][0]['blocks'][1]['purpose'] == 'input'
    selected = dict(ref(row), block_ids=[first.blocks[1].id])
    image, _ = co.compile_input(runtime.task_execution_state, 'generate_image', {}, selected)
    assert image['mode'] == 'image_to_image' and len(image['references']) == 1
    assert image['prompt'] == texts[2] and image['aspect_ratio'] == '3:4'
    with pytest.raises(TaskError, match='CONTENT_BLOCK_DISPLAY_ONLY'):
        co.compile_input(runtime.task_execution_state, 'generate_image', {},
                         dict(selected, block_ids=[document.shared_blocks[0].id, first.blocks[1].id]))


@pytest.mark.parametrize('finish', ['length', 'stop'])
async def test_strict_draft_rejects_unfinished_json_without_resampling(finish):
    runtime, prepared, handler, request = await prompt_case(ordinary_reply=True)
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    calls = 0
    text = '首段保留。'

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield StreamChunk(content='{"shared_blocks":[],"items":[{"blocks":[{"markdown":"' + text)
        yield StreamChunk(finish_reason=finish)

    sink, blocks, _ = await run_content_loop(runtime, prepared, handler, request, model)
    assert calls == 1
    assert sink.text == text
    assert not co.catalog(runtime.task_execution_state)
    assert any('尚未保存' in b.get('text', '') for b in blocks)


def test_complete_contract_rejects_wrong_cardinality_and_template_copy():
    placeholder = '【填写实际提示词】'
    raw = json.dumps({'shared_blocks': [], 'items': [{'blocks': [block(placeholder)]}]}, ensure_ascii=False)
    for count, instructions in [(2, ''), (1, placeholder)]:
        parser = SkillDraft(response_format(count), instructions)
        assert parser.feed(raw) == placeholder
        assert parser.completed() is None


def test_only_supported_dashscope_request_serializes_the_strict_format():
    from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
    adapter = DashScopeChatAdapter(api_key='offline', model='qwen3.8-flash')
    options = {'stream': True, 'thinking_mode': 'disabled', 'reasoning_effort': None}
    format = response_format(1)
    assert adapter._request_body([], **options, response_format=format)['response_format'] == format
    assert 'response_format' not in adapter._request_body([], **options)


async def test_strict_save_retries_the_same_checkpoint_after_transaction_rollback():
    from services.conversation_commands import SafePoint
    from services.handlers.chat.executor import ChatGenerationExecutor
    from psycopg.errors import SerializationFailure
    writes = []

    class Store:
        async def write(self, **kw):
            writes.append(kw)
            if len(writes) == 1:
                raise SerializationFailure()
            return {'outcome': 'saved'}

    writer = ChatGenerationExecutor(None, replay_checkpoint_store=Store())
    claim = SimpleNamespace(task_id='task', execution_token='token')
    payload = {'_content_preview_v1': {'reply_protocol': 'strict_json'}, '_content_response_v1': {'reply_source': True}}
    assert (await writer._write_replay_checkpoint(claim, SafePoint.AFTER_TOOL, payload))['outcome'] == 'saved'
    assert len(writes) == 2 and writes[0] == writes[1]


async def test_supported_model_keeps_json_off_for_skill_followup(monkeypatch):
    from tests.semantic_fixtures import semantic_request
    runtime, prepared, handler, request = await prompt_case(ordinary_reply=True)
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    request = semantic_request(request, 'explain')
    adapter, build = track_turn(monkeypatch, prepared, handler)

    async def model(**kwargs):
        assert 'response_format' not in kwargs
        assert 'response_format' not in adapter._request_body(stream=True, **kwargs)
        assert build.call_count == 1
        yield StreamChunk(content='补充说明。')
        yield StreamChunk(finish_reason='stop')

    sink, _, _ = await run_content_loop(runtime, prepared, handler, request, model)
    assert sink.text == '补充说明。'
    assert not co.catalog(runtime.task_execution_state)


@pytest.mark.parametrize(('wording', 'intent'), [
    ('我想参考这个产品做一个新品，你可以帮我写一段提示词？', 'write'),
    ('借用附件里的产品风格，先帮我起一份图像模型能用的文字稿。', 'write'),
    ('这张当视觉参考，给个新品画面描述，图片随后再做。', 'write'),
    ('用附件做视觉参考，写好方案并帮我出图。', 'write_then_submit_images'),
])
async def test_ordinary_product_prompt_streams_and_compiles_its_own_input(wording, intent):
    from dataclasses import replace

    from schemas.message import ImagePart, TextPart
    from services.task_execution import request_resolution as rr
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    from tests.test_content_objects import case

    runtime, prepared, handler, request = case()
    anchor = str(runtime.task_bootstrap.input_message_id)
    request = replace(request, content=[TextPart(text=wording), ImagePart(name='原图.png', workspace_path='原图.png')],
                      context_anchor=SimpleNamespace(input_message_id=anchor, base_revision=0))
    runtime.checkpoint_base[rr.CONTEXT] = {
        'input_message_id': anchor, 'requests': [], 'catalog_version': 2, 'image_reference_version': 1,
    }
    # Replay the incident's contradictory first-stage selection. The author
    # checks the actual request and emits a material choice at the proper scope.
    source = {'message_id': anchor, 'content_index': 1}
    analysis = {'reference': source, 'role': '看图', 'usage': 'analysis'}
    frame = ImageRequestContext(image_plan=True, materials=[analysis],
        target=rr.Target(kind='image', basis='current_input', source_message_id=anchor, content_index=1),
        focus='current_request')
    runtime.checkpoint_base[rr.CONTEXT]['requests'].append({
        'message_id': anchor, 'source_sha256': 'a' * 64, 'root_task_id': runtime.task_id,
        'images': [{'name': '原图.png', 'reference': source}], 'text_excerpt': wording,
    })
    decision = rr.freeze_frame(runtime, request, frame, intent, image_count=2)
    assert 'materials' not in decision['action']['request_context']
    from services.task_execution.image_reference_catalog import for_runtime
    short = for_runtime(runtime).encode({'reference': source})['reference']
    material = {'reference': short, 'role': '产品参考', 'usage': 'input'}
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    sink = CollectingExecutionSink()
    title = '# 给店主的阅读说明'
    first = '象牙白手账本，角落自然翘起。'
    constraint = '保持参考原图的装订，不添加水印。'
    display = '也可以考虑蓝色封面，留给下一版。'
    draft = {'shared_blocks': [block(title, 'display'), block(constraint)], 'items': [
        {'title': '日光版', 'blocks': [block(first), block(display, 'display')], 'materials': [material],
         'options': {'aspect_ratio': '1:1', 'resolution': '1K', 'output_format': 'png'}},
        {'title': '森林版', 'blocks': [block('绿叶远景中的产品。')], 'materials': []},
    ]}

    async def model(**kwargs):
        if 'response_format' not in kwargs:
            assert intent == 'write_then_submit_images' and co.catalog(runtime.task_execution_state)
            yield StreamChunk(finish_reason='stop')
            return
        assert kwargs['response_format']['json_schema']['name'] == 'image_plan'
        assert not kwargs['tools']
        raw = json.dumps(draft, ensure_ascii=False)
        split = raw.index(first) + len(first)
        yield StreamChunk(content=raw[:split])
        assert first in sink.text and display not in sink.text
        assert not co.catalog(runtime.task_execution_state)
        yield StreamChunk(content=raw[split:])
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(runtime, prepared, handler, request, model, sink=sink)
    row, = co.catalog(runtime.task_execution_state)
    _, doc, selected = co.load(runtime.task_execution_state, ref(row))
    assert sink.text.startswith(co.render(doc)) and sink.text.count(first) == 1
    if intent == 'write_then_submit_images':
        assert runtime.checkpoint_base['_content_response_v1']['phase'] == 'committed'
    native, proof = co.compile_input(runtime.task_execution_state, 'generate_image', {}, ref(row))
    assert native['prompt'] == constraint + '\n\n' + first
    assert native['mode'] == 'image_to_image'
    assert [(r['message_id'], r['content_index']) for r in native['references']] == [(anchor, 1)]
    assert native['output_format'] == 'png'
    second, _ = co.compile_input(runtime.task_execution_state, 'generate_image', {}, ref(row, 2))
    assert second['mode'] == 'text_to_image' and not second['references']
    assert proof['assembly']['block_ids'] == [doc.shared_blocks[1].id, selected.blocks[0].id]
    with pytest.raises(TaskError, match='CONTENT_IMAGE_PROMPT_SELECTION_INCOMPLETE'):
        co.compile_input(runtime.task_execution_state, 'generate_image', {},
            dict(ref(row), block_ids=[selected.blocks[0].id]))
    with pytest.raises(TaskError, match='CONTENT_IMAGE_MATERIAL_SELECTION_CHANGED'):
        co.compile_input(runtime.task_execution_state, 'generate_image', {},
            dict(ref(row), image_override=[{'file_id': 'other-reference'}]),
            request_context=ImageRequestContext())
    handler._execute_tool_calls.assert_not_awaited()


async def test_image_plan_can_ask_for_a_specific_reference_before_saving():
    from dataclasses import replace

    from schemas.message import ImagePart, TextPart
    from services.task_execution import request_resolution as rr
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    from tests.test_content_objects import case

    runtime, prepared, handler, request = case()
    anchor = str(runtime.task_bootstrap.input_message_id)
    request = replace(request, content=[TextPart(text='参考图片写一套出图方案。'),
        ImagePart(name='甲.png', workspace_path='甲.png'), ImagePart(name='乙.png', workspace_path='乙.png')],
        context_anchor=SimpleNamespace(input_message_id=anchor, base_revision=0))
    from tests.test_request_resolution import anchored_catalog
    request = anchored_catalog(runtime, request, revision=0)
    frame = ImageRequestContext(image_plan=True, target=rr.Target(kind='current', basis='current_input'), focus='current_request')
    rr.freeze_frame(runtime, request, frame, 'write')
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    question = '两张参考图里，你想以哪张作为主体？'

    async def model(**kwargs):
        assert kwargs['response_format']['json_schema']['name'] == 'image_plan'
        yield StreamChunk(content=json.dumps({'shared_blocks': [], 'items': [], 'clarification': question},
                                            ensure_ascii=False), finish_reason='stop')

    _, blocks, totals = await run_content_loop(runtime, prepared, handler, request, model)
    assert totals.text.count(question) == 1 and blocks[-1]['task_status'] == 'waiting_input'
    assert not co.catalog(runtime.task_execution_state)
    handler._execute_tool_calls.assert_not_awaited()
