"""Ordinary prose is visible before its unchanged native save completes."""
import asyncio
import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from schemas.message import TextPart, ImagePart
from services.adapters.types import StreamChunk, ToolCallDelta
from services.conversation_commands import SafePoint
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from tests.test_content_objects import case, ref, run_content_loop
from tests.content_execution_fixtures import compile_all_saved_blocks
from tests.semantic_fixtures import semantic_request


@pytest.mark.parametrize('same_body', [True, False])
@pytest.mark.parametrize('transport', ['collecting', 'websocket'])
async def test_prose_visible_before_save_then_one_final_block_and_original_reference(same_body, transport):
    r, p, h, q = case()
    source = str(r.task_bootstrap.input_message_id)
    q = replace(q, content=[TextPart(text='参考原图写一条完整提示词，先不生图'),
                            ImagePart(name='产品.png', workspace_path='original.png')],
                context_anchor=SimpleNamespace(input_message_id=source, base_revision=0))
    q = semantic_request(q, 'write', reference_usage='input')
    from services.task_execution import request_resolution as rr
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': source, 'requests': [], 'image_reference_version': 1}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    text = '米白色手账本。\n保留原图结构与扣带，中文😀不改写。'
    saved_text = text if same_body else '正式原稿：' + text
    args = {'text': saved_text}
    wire = []
    committed = False
    sink = CollectingExecutionSink()
    if transport == 'websocket':
        from unittest.mock import AsyncMock
        from services.handlers.chat.execution_sink import WebSocketExecutionSink
        from tests.test_chat_execution_sink import _WebSocket
        socket = _WebSocket()
        sink = WebSocketExecutionSink(task_id=r.task_id, conversation_id=r.conversation_id,
            message_id='assistant', user_id=q.user_id, model_id='test', websocket=socket,
            save_content=AsyncMock(), save_blocks=AsyncMock())
    publish = sink.on_block
    async def show(block):
        wire.append(copy.deepcopy(block))
        if block.get('content_artifact_id'):
            assert committed
        await publish(block)
    sink.on_block = show
    async def checkpoint(point, payload):
        nonlocal committed
        if point is SafePoint.AFTER_TOOL and co.catalog(r.task_execution_state):
            committed = True
        return {'outcome': 'saved'}
    r._replay_checkpoint_callback = checkpoint
    samples = []
    async def model(**kwargs):
        samples.append(kwargs)
        assert len(samples) == 1
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert 'reply_text' not in tool['parameters']['properties']
        yield StreamChunk(content=text[:8])
        assert sink.text == text[:8] and not co.catalog(r.task_execution_state)
        if transport == 'websocket':
            assert socket.messages  # A wire event arrived while the provider is still generating.
        yield StreamChunk(content=text[8:])
        await asyncio.sleep(.11)
        raw = json.dumps(args, ensure_ascii=False)
        cut = len(raw) // 2
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
                                                   arguments_delta=raw[:cut])])
        assert text in sink.text  # Analysis is never cleared while distinct parameters arrive.
        await asyncio.sleep(.11)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, arguments_delta=raw[cut:])])
        assert sink.text == saved_text and not co.catalog(r.task_execution_state)
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    assert len([b for b in blocks if b['type'] == 'text']) == 1, (blocks, r.checkpoint_base.get('_content_preview_v1'))
    final, = [b for b in blocks if b['type'] == 'text']
    assert final['text'] == sink.text == totals.text == saved_text
    assert sink.blocks == blocks
    row, = co.catalog(r.task_execution_state)
    native, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row))
    assert native['prompt'] == saved_text
    assert native['references'] == [{'message_id': source, 'content_index': 1, 'role': '原图参考'}]
    assert final['content_artifact_id'] == row['artifact_id']
    assert final['content_incomplete'] is False
    assert len({b['content_delivery_id'] for b in wire if b.get('content_delivery_id')}) == 2
    assert wire[-1]['type'] == 'content_delivery_status'
    assert 'text' not in wire[-1]
    h._execute_tool_calls.assert_not_awaited()

@pytest.mark.parametrize('distinct', [False, True])
async def test_interrupted_save_keeps_visible_prose_and_resumes_original_call_without_resampling(distinct):
    from services.task_execution import request_resolution as rr
    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id),
                                  'requests': [], 'image_reference_version': 1}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    text = '原始正文，中文😀与换行\n保存失败也必须保留。'
    saved_text = '独立提示词正文。' if distinct else text
    rounds = 0
    sink = CollectingExecutionSink()
    blocks = []
    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        assert rounds == 1
        yield StreamChunk(content=text)
        assert sink.text == text and not co.catalog(r.task_execution_state)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps({'text': saved_text}, ensure_ascii=False))])
        yield StreamChunk(finish_reason='tool_calls')
    interrupted = False
    async def checkpoint(point, payload):
        nonlocal interrupted
        if point is SafePoint.BEFORE_TOOL and not interrupted:
            interrupted = True
            raise RuntimeError('save interrupted')
        return {'outcome': 'saved'}
    r._replay_checkpoint_callback = checkpoint
    with pytest.raises(RuntimeError, match='save interrupted'):
        await run_content_loop(r, p, h, q, model, blocks=blocks, sink=sink)
    assert text in sink.text and not co.catalog(r.task_execution_state)
    assert len([b for b in blocks if b['type'] == 'text']) == (2 if distinct else 1)
    assert not blocks[0].get('content_artifact_id')
    await run_content_loop(r, p, h, q, model, blocks=blocks, sink=sink)
    final, = [b for b in blocks if b.get('content_artifact_id')]
    assert final['text'] == saved_text
    assert sink.text == (text + saved_text if distinct else text)
    assert rounds == 1
    h._execute_tool_calls.assert_not_awaited()

async def test_late_shared_block_keeps_existing_display_order_without_changing_saved_document():
    from services.task_execution import request_resolution as rr
    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id),
                                  'requests': [], 'image_reference_version': 1}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    body = '完整新产品提示词。保留原有结构。'
    shared = '## 参考说明\n柔和自然光。'
    args = {'document': {'items': [{'blocks': [{'text': body}]}],
                         'shared_blocks': [{'text': shared, 'purpose': 'display'}]}}
    expected = body + '\n\n' + shared
    sink = CollectingExecutionSink()
    events = []
    publish = sink.on_block
    async def show(block):
        events.append(copy.deepcopy(block))
        await publish(block)
    sink.on_block = show
    async def model(**kwargs):
        yield StreamChunk(content='我先分析，再给出完整提示词。')
        assert sink.text and not co.catalog(r.task_execution_state)
        await asyncio.sleep(.11)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps(args, ensure_ascii=False))])
        assert sink.text == '我先分析，再给出完整提示词。' + expected and not co.catalog(r.task_execution_state)
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    analysis, final = [b for b in blocks if b['type'] == 'text']
    assert analysis['text'] == '我先分析，再给出完整提示词。'
    assert not analysis.get('content_artifact_id')
    assert analysis['content_delivery_id'] != final['content_delivery_id']
    assert final['text'] == expected
    assert sink.text == totals.text == analysis['text'] + expected
    assert events[-1]['type'] == 'content_delivery_status' and 'text' not in events[-1]
    row, = co.catalog(r.task_execution_state)
    _, document, item = co.load(r.task_execution_state, ref(row))
    assert document.shared_blocks[0].text == shared and item.blocks[0].text == body
    assert co.render(document) == shared + '\n\n' + body
    native, _ = co.compile_input(r.task_execution_state, 'generate_image', {},
                                {**ref(row), 'block_ids': [item.blocks[0].id]})
    assert native['prompt'] == body
    h._execute_tool_calls.assert_not_awaited()

@pytest.mark.parametrize('narrative', ['', '先分析参考图。', '提示词正文。完成说明。', '先说明。提示词正文。完成说明。'])
async def test_display_sources_do_not_create_an_executable_artifact(narrative):
    from services.task_execution import request_resolution as rr
    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id), 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    body = '提示词正文。'
    sink = CollectingExecutionSink()
    async def model(**kwargs):
        yield StreamChunk(content=narrative)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps({'text': body}, ensure_ascii=False))])
        assert narrative in sink.text
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    row, = co.catalog(r.task_execution_state)
    native, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row))
    assert native['prompt'] == body  # Analysis never leaks into executable input.
    texts = [b for b in blocks if b['type'] == 'text']
    assert sink.text == totals.text == ''.join(b['text'] for b in texts)
    assert sink.text.count(body) == 1 and narrative in sink.text
    assert sum(bool(b.get('content_artifact_id')) for b in texts) == 1
    for block in texts:
        if not block.get('content_artifact_id'):
            with pytest.raises(ValueError):
                co.load(r.task_execution_state, {**ref(row), 'artifact_id': block['content_delivery_id']})
    h._execute_tool_calls.assert_not_awaited()

async def test_content_after_save_parameters_stays_after_the_draft():
    from services.task_execution import request_resolution as rr
    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id), 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    sink = CollectingExecutionSink()
    async def model(**kwargs):
        yield StreamChunk(content='开头说明。')
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps({'text': '提示词正文。'}, ensure_ascii=False))])
        yield StreamChunk(content='结尾说明。')
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    texts = [b for b in blocks if b['type'] == 'text']
    assert [b['text'] for b in texts] == ['开头说明。', '提示词正文。', '结尾说明。']
    assert sink.text == totals.text == ''.join(b['text'] for b in texts)
    assert not texts[0].get('content_artifact_id') and not texts[2].get('content_artifact_id')
    assert texts[1]['content_artifact_id']

async def test_analysis_does_not_shift_the_numbered_draft_catalog():
    from services.task_execution import request_resolution as rr
    r, p, h, q = case()
    q = semantic_request(q, 'write')
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id), 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    async def model(**kwargs):
        yield StreamChunk(content='分析说明，不是一号稿件。')
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps({'document': {'items': [
                {'title': '第一方案', 'blocks': [{'text': '第一份原文。'}]},
                {'title': '第二方案', 'blocks': [{'text': '第二份原文。'}]}]}}, ensure_ascii=False))])
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    native, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row, 2))
    assert native['prompt'] == '第二份原文。'
    analysis, draft = [b for b in blocks if b['type'] == 'text']
    assert not analysis.get('content_artifact_id') and draft['content_artifact_id'] == row['artifact_id']
    assert len(row['items']) == 2

@pytest.mark.parametrize('with_skill', [False, True])
async def test_single_authoring_instruction_only_applies_to_ordinary_new_drafts(with_skill):
    from services.handlers.chat import content_tools
    from services.task_execution import request_resolution as rr
    if with_skill:
        from tests.test_prompt_items_delivery import prompt_case
        r, p, h, q = await prompt_case()
    else:
        r, p, h, q = case()
        q = semantic_request(q, 'write')
    source = str(r.task_bootstrap.input_message_id)
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': source, 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    sampled = 0
    async def model(**kwargs):
        nonlocal sampled
        sampled += 1
        instructions = [m.get('content') for m in kwargs['messages'] if m.get('role') == 'system']
        assert (content_tools.ORDINARY_DRAFT_INSTRUCTION in instructions) is (not with_skill)
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert tool['description'].startswith(content_tools.ORDINARY_DRAFT_INSTRUCTION) is (not with_skill)
        assert 'tool_choice' not in kwargs
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='save', name=co.SAVE,
            arguments_delta=json.dumps({'text': '完整稿件，仅创作一次。', 'delivery_complete': True,
                                       'continue_execution': False}, ensure_ascii=False))])
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert sampled == 1 and len(co.catalog(r.task_execution_state)) == 1
    assert len([b for b in blocks if b.get('content_artifact_id')]) == 1
    h._execute_tool_calls.assert_not_awaited()


def test_ordinary_guidance_preserves_schema_binding_examples_and_shared_definitions():
    from services.handlers.chat import content_tools
    original = content_tools.model_tools([co.SCHEMA], writing_new=True)
    before = copy.deepcopy(original)
    projected = content_tools.ordinary_draft_tools(original)
    assert original == before
    source = next(t['function'] for t in before if t['function']['name'] == co.SAVE)
    target = next(t['function'] for t in projected if t['function']['name'] == co.SAVE)
    assert {k: v for k, v in target['parameters'].items() if k != 'examples'} == {
        k: v for k, v in source['parameters'].items() if k != 'examples'}
    assert target['parameters']['examples'][1:] == source['parameters']['examples']


@pytest.mark.parametrize(('wording', 'context'), [
    ('看附件写视频脚本，视频等我确认后再做。', {'media': {'tool': 'generate_video', 'wait_all': True}}),
    ('用附件整理文字报告，再导出成文件。', {'deliveries': ['code_execute']}),
])
async def test_analysis_attachment_keeps_video_and_file_drafts_on_the_ordinary_path(wording, context):
    from services.task_execution import request_resolution as rr
    from services.tools import build_legacy_catalog

    runtime, prepared, handler, request = case()
    source = str(runtime.task_bootstrap.input_message_id)
    request = replace(request, content=[TextPart(text=wording), ImagePart(name='资料.png', workspace_path='资料.png')],
                      context_anchor=SimpleNamespace(input_message_id=source, base_revision=0))
    target = {'kind': 'current', 'basis': 'current_input'}
    request = semantic_request(request, 'write', target=target, reference_usage='analysis', **context)
    runtime.checkpoint_base[rr.CONTEXT] = {'input_message_id': source, 'requests': []}
    rr.freeze(runtime, request, target)
    prepared.adapter.provider = 'dashscope'
    prepared.adapter.model_id = 'qwen3.8-flash'
    prepared.core_tools = [build_legacy_catalog().require('generate_video').to_schema()]
    samples = 0

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert 'response_format' not in kwargs
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert 'reply_text' not in tool['parameters']['properties']
        if samples == 1:
            raw = json.dumps({'text': '根据附件整理的完整文稿。'}, ensure_ascii=False)
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, name=co.SAVE, id='plain-save',
                                                       arguments_delta=raw)], finish_reason='tool_calls')
        else:
            yield StreamChunk(finish_reason='stop')

    _, blocks, _ = await run_content_loop(runtime, prepared, handler, request, model)
    row, = co.catalog(runtime.task_execution_state)
    _, _, item = co.load(runtime.task_execution_state, ref(row))
    assert item.blocks[0].purpose is None
    assert item.materials[0].usage == 'analysis'
    assert any(block.get('content_artifact_id') == row['artifact_id'] for block in blocks)
    handler._execute_tool_calls.assert_not_awaited()
