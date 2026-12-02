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


async def test_strict_draft_streams_and_saves_the_same_markdown():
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

    async def model(**kwargs):
        assert kwargs['response_format']['json_schema']['strict'] is True
        schema = kwargs['response_format']['json_schema']['schema']
        item_properties = schema['properties']['items']['items']['properties']
        assert not {'materials', 'options'} & item_properties.keys()
        assert not kwargs['tools']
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


async def test_supported_model_keeps_json_off_for_skill_followup():
    from tests.semantic_fixtures import semantic_request
    runtime, prepared, handler, request = await prompt_case(ordinary_reply=True)
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    request = semantic_request(request, 'explain')

    async def model(**kwargs):
        assert 'response_format' not in kwargs
        yield StreamChunk(content='补充说明。')
        yield StreamChunk(finish_reason='stop')

    sink, _, _ = await run_content_loop(runtime, prepared, handler, request, model)
    assert sink.text == '补充说明。'
    assert not co.catalog(runtime.task_execution_state)
