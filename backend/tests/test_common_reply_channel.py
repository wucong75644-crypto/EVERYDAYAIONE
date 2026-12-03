"""New-draft display is independent of registration for plain and Skill sources."""
import asyncio
import copy
import json
from dataclasses import replace

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.conversation_commands import SafePoint
from services.handlers.chat.actor_sink import ActorWebSink
from services.handlers.chat.outcome_builder import build_content_parts
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.reply_content_source import PlainReplyDocument
from tests.test_chat_actor_sink import _DB, _DeliveryStore, _WebSocket, _delivery
from tests.test_content_objects import ref, run_content_loop
from tests.test_prompt_items_delivery import prompt_case
from tests.test_reply_content_source import MARKUP, VISIBLE
from tests.test_structured_skill_reply import block

PLAIN = '共同说明。\r\n\n# 方案1：晨光😀\n保留封面。\n```text\n不改变结构。\n```\n\n# 方案2：夜景\n保留产品原文。'


async def source_case(source):
    r, p, h, q = await prompt_case(ordinary_reply=True, size={'aspect_ratio': '3:4', 'resolution': '2K'})
    if source.startswith('plain'):
        if source == 'plain_empty':
            r.skill_runtime.active.clear()
            r.skill_runtime.resident.clear()
        else:
            r.skill_runtime = None
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': str(r.task_bootstrap.input_message_id), 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    if source == 'strict':
        p.adapter.provider, p.adapter.model_id = 'dashscope', 'qwen3.8-flash'
        value = {'shared_blocks': [], 'items': [{'blocks': [block('第一份😀。')]}, {'blocks': [block('第二份。')]}]}
        wire, visible = json.dumps(value, ensure_ascii=True), '第一份😀。\n\n第二份。'
    elif source == 'marked':
        wire, visible = MARKUP, VISIBLE
    else:
        wire = visible = PLAIN
    return r, p, h, q, wire, visible


@pytest.mark.parametrize('source', ['plain', 'plain_empty', 'marked', 'strict'])
async def test_actor_displays_complete_body_while_registration_is_blocked(source):
    r, p, h, q, wire, visible = await source_case(source)
    db, store, ws = _DB([]), _DeliveryStore(), _WebSocket()
    delivery = replace(_delivery(), task_id=r.task_id, conversation_id=q.conversation_id)
    sink = ActorWebSink(db, delivery, r.cancellation_event, ws, store)
    reached, release = asyncio.Event(), asyncio.Event()
    samples = 0

    async def checkpoint(point, payload):
        if point is SafePoint.BEFORE_TOOL:
            reached.set()
            await release.wait()
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        if source.startswith('plain'):
            assert 'response_format' not in kwargs
            assert all('[[PLAN:' not in m.get('content', '') for m in kwargs['messages'] if isinstance(m.get('content'), str))
        for start in range(0, len(wire), 3):
            yield StreamChunk(content=wire[start:start+3])
        assert any(kind == 'message_chunk' for kind, _ in store.events)
        assert not co.catalog(r.task_execution_state)
        yield StreamChunk(finish_reason='stop')

    running = asyncio.create_task(run_content_loop(r, p, h, q, model, sink=sink))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        chunks = ''.join(payload['chunk'] for kind, payload in store.events if kind == 'message_chunk')
        assert chunks == visible and not co.catalog(r.task_execution_state)
        statuses = [payload['block'] for kind, payload in store.events if kind == 'content_block_add']
        assert statuses[-1]['content_body_state'] == 'complete'
        assert statuses[-1]['content_registration_state'] == 'pending'
        assert 'text' not in statuses[-1] and 'content_artifact_id' not in statuses[-1]
        # Actual Actor progress/snapshot already contains the full original before registration.
        assert store.snapshots[-1][0] == visible
        release.set()
        _, blocks, totals = await asyncio.wait_for(running, 3)
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert samples == 1 and totals.text == visible
    texts = [b for b in blocks if b['type'] == 'text']
    assert len(texts) == 1 and texts[0]['text'] == visible
    row, = co.catalog(r.task_execution_state)
    assert len(row['items']) == 2
    statuses = [payload['block'] for kind, payload in store.events if kind == 'content_block_add']
    assert statuses[-1]['content_registration_state'] == 'committed'
    assert all('text' not in status for status in statuses)
    persisted = [p.model_dump(mode='json', exclude_none=True) for p in build_content_parts(blocks, fallback_text=totals.text)]
    assert persisted[0]['text'] == visible and persisted[0]['content_body_state'] == 'complete'
    frozen = type(r.task_execution_state).model_validate_json(r.task_execution_state.model_dump_json())
    _, doc, item = co.load(frozen, ref(row, 2))
    if source.startswith('plain'):
        assert ''.join(b.text for b in (*doc.shared_blocks, *(b for i in doc.items for b in i.blocks))) == visible
    selected = {**ref(row, 2), 'block_ids': [b.id for b in item.blocks if b.purpose != 'display']}
    compiled, _ = co.compile_input(frozen, 'generate_image', {}, selected)
    assert compiled['aspect_ratio'] == '3:4' and compiled['resolution'] == '2K'
    assert compiled['mode'] == 'image_to_image'
    assert '夜景' in compiled['prompt'] if source.startswith('plain') else '第二' in compiled['prompt'] or '夜景' in compiled['prompt']
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('source', ['plain', 'marked', 'strict'])
async def test_registration_checkpoint_failure_resumes_same_body_without_sampling(source):
    r, p, h, q, wire, visible = await source_case(source)
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    sink, blocks = CollectingExecutionSink(), []
    paused, samples = False, 0

    async def checkpoint(point, payload):
        nonlocal paused
        if point is SafePoint.BEFORE_TOOL and not paused:
            paused = True
            raise RuntimeError('registration unavailable')
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1
        yield StreamChunk(content=wire)
        yield StreamChunk(finish_reason='stop')

    with pytest.raises(RuntimeError, match='registration unavailable'):
        await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    assert sink.text == visible and not co.catalog(r.task_execution_state)
    assert blocks[0]['content_body_state'] == 'complete'
    # Serialize the actual proposal and visible source as a process restart would.
    r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    blocks[:] = copy.deepcopy(blocks)
    _, blocks, totals = await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    assert samples == 1 and sink.text == totals.text == visible
    assert len(co.catalog(r.task_execution_state)) == 1
    assert len([b for b in blocks if b['type'] == 'text']) == 1


@pytest.mark.parametrize('finish', ['length', 'incomplete'])
async def test_plain_truncation_keeps_text_and_never_registers_or_reauthors(finish):
    r, p, h, q, _, _ = await source_case('plain')
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        assert calls == 1
        yield StreamChunk(content='# 方案1\n未完成😀。')
        yield StreamChunk(finish_reason=finish)

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert sink.text.startswith('# 方案1\n未完成😀。')
    assert blocks[0]['content_body_state'] == 'interrupted'
    assert blocks[0]['content_registration_state'] == 'failed'
    assert not co.catalog(r.task_execution_state)


def test_plain_single_body_and_ambiguous_numbering():
    parser = PlainReplyDocument()
    text = '无标题原文\r\n保留 😀 空格  与代码。'
    assert parser.feed(text) == text
    assert parser.completed()['items'][0]['blocks'][0]['text'] == text
    parser = PlainReplyDocument(expected_count=2)
    parser.feed(text)
    assert parser.completed() is None
    parser = PlainReplyDocument()
    parser.feed('# 方案1\n一。\n# 方案3\n三。')
    assert parser.completed() is None


def test_waiting_indices_are_a_minimum_not_an_exact_group_size():
    parser = PlainReplyDocument(minimum_count=2)
    parser.feed('# 方案1\n一。\n# 方案2\n二。\n# 方案3\n三。')
    assert len(parser.completed()['items']) == 3
    parser = PlainReplyDocument()
    parser.feed('# 方案一\n一。\n# 方案三\n三。')
    assert parser.completed() is None


def test_delayed_registration_status_cannot_downgrade_a_saved_body():
    from services.handlers.chat.content_stream import upsert
    body = {'type': 'text', 'text': '原文😀', 'content_delivery_id': 'body',
            'content_artifact_id': 'saved', 'content_incomplete': False,
            'content_body_state': 'complete', 'content_registration_state': 'committed'}
    blocks = [copy.deepcopy(body)]
    upsert(blocks, {'type': 'content_delivery_status', 'content_delivery_id': 'body',
                   'content_bytes': len(body['text'].encode()), 'content_registration_state': 'pending'})
    assert blocks == [body]


def test_oversized_numbered_block_preserves_display_without_a_save_document():
    parser = PlainReplyDocument()
    original = '# 方案1\n' + '字' * 33000
    assert parser.feed(original) == original
    assert parser.completed() is None


@pytest.mark.parametrize('source', ['plain', 'marked'])
@pytest.mark.parametrize('interrupt', [False, True])
async def test_body_with_terminal_explanation_registers_once_without_reauthoring(source, interrupt):
    r, p, h, q, wire, visible = await source_case(source)
    samples, stopped = 0, False
    blocks = []
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    sink = CollectingExecutionSink()

    async def checkpoint(point, payload):
        nonlocal stopped
        if point is SafePoint.BEFORE_TOOL and interrupt and not stopped:
            stopped = True
            raise RuntimeError('before body registration')
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1, 'A completed body must not be authored again'
        yield StreamChunk(content=wire)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='after-body',
            name='respond_without_execution', arguments_delta=json.dumps(
                {'purpose': 'explanation', 'text': '已在上方提供正文。'}))])
        yield StreamChunk(finish_reason='tool_calls')

    if interrupt:
        with pytest.raises(RuntimeError, match='before body registration'):
            await run_content_loop(r, p, h, q, model, blocks, sink=sink)
        assert sink.text == visible and not co.catalog(r.task_execution_state)
        r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    row, = co.catalog(r.task_execution_state)
    assert samples == 1 and len(row['items']) == 2
    body, = [b for b in blocks if b.get('content_artifact_id')]
    assert body['text'] == visible and body['content_registration_state'] == 'committed'
    assert sink.text.count(visible) == 1
    assert not any('Current content action correction' in str(m.get('content')) for m in p.messages)
    h._execute_tool_calls.assert_not_awaited()


async def test_unrecognized_plain_boundaries_keep_body_and_fail_registration_without_reauthoring():
    r, p, h, q, _, _ = await source_case('plain')
    visible = '方案1\n晨光文具海报。\n\n方案2\n夜景文具广告。'
    samples = 0

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1
        yield StreamChunk(content=visible)
        yield StreamChunk(finish_reason='stop')

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert sink.text.startswith(visible) and sink.text.count(visible) == 1
    assert blocks[0]['text'] == visible
    assert blocks[0]['content_registration_state'] == 'failed'
    assert blocks[0]['content_incomplete'] is False
    assert len(blocks) == 1
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


async def test_completed_unindexed_reply_resumes_without_another_model_or_body_copy():
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    r, p, h, q, _, _ = await source_case('plain')
    text = '方案1\n晨光。\n\n方案2\n夜景。'
    samples, blocks, sink = 0, [], CollectingExecutionSink()

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1
        yield StreamChunk(content=text)
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    r.checkpoint_base = json.loads(json.dumps(r.checkpoint_base))
    blocks[:] = copy.deepcopy(blocks)
    await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    assert samples == 1 and sink.text == text
    assert len(blocks) == 1 and blocks[0]['text'] == text
    assert blocks[0]['content_incomplete'] is False and not co.catalog(r.task_execution_state)


def test_unindexed_peer_headings_are_not_silently_registered_as_one_item():
    parser = PlainReplyDocument()
    text = '### 封面方向甲\n晨光。\n\n### 封面方向乙\n夜景。'
    assert parser.feed(text) == text
    assert parser.completed() is None


@pytest.mark.parametrize(('intent', 'context', 'execute'), [
    ('write', {}, False), ('write_then_submit_images', {}, True),
    ('write', {'deliveries': ['code_execute']}, True),
])
async def test_reply_metadata_examples_explicitly_preserve_execution_control(intent, context, execute):
    from jsonschema import Draft202012Validator
    from tests.semantic_fixtures import semantic_request
    r, p, h, q, _, _ = await source_case('plain')
    q = semantic_request(q, intent, **context)
    class Captured(Exception):
        pass

    async def model(**kwargs):
        schema = next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        assert 'reply_text' in schema['properties']
        for example in schema['examples']:
            Draft202012Validator(schema).validate(example)
            assert example['continue_execution'] is execute
        raise Captured()
        yield

    with pytest.raises(Captured):
        await run_content_loop(r, p, h, q, model)
    h._execute_tool_calls.assert_not_awaited()


async def test_unindexed_body_with_requested_execution_still_reports_missing_registration():
    from tests.semantic_fixtures import semantic_request
    r, p, h, q, _, _ = await source_case('plain')
    q = semantic_request(q, 'write_then_submit_images')
    text = '方案1\n晨光。\n\n方案2\n夜景。'

    async def model(**kwargs):
        yield StreamChunk(content=text)
        yield StreamChunk(finish_reason='stop')

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert blocks[0]['text'] == text and blocks[0]['content_incomplete'] is False
    assert any('尚未保存为可执行方案' in block.get('text', '') for block in blocks)
    assert not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


async def test_clarification_keeps_its_existing_waiting_flow_without_automatic_registration():
    r, p, h, q, wire, visible = await source_case('plain')
    samples = 0

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1
        yield StreamChunk(content=wire)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='ask',
            name='respond_without_execution', arguments_delta=json.dumps(
                {'purpose': 'clarification', 'text': '请确认要采用哪个方案？'}))])
        yield StreamChunk(finish_reason='tool_calls')

    sink, _, _ = await run_content_loop(r, p, h, q, model)
    assert sink.text.count(visible) == 1
    assert not co.catalog(r.task_execution_state)
    assert r.checkpoint_base['_request_response_v1']['waiting_for_input'] is True
    h._execute_tool_calls.assert_not_awaited()
