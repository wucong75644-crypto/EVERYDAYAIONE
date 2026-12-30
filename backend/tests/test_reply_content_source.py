"""New authoring streams text once and builds the existing save payload."""
import json

import pytest
from jsonschema import Draft202012Validator

from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import content_objects as co
from services.task_execution.reply_content_source import ReplyDocument
from tests.content_execution_fixtures import compile_all_saved_blocks
from tests.test_content_objects import ref, run_content_loop
from tests.test_prompt_items_delivery import prompt_case


MARKUP = ('[[SHARED:1]]\n## 公用说明\n保留产品结构。\n'
          '[[PLAN:1]]\n# 方案一\n\n[[BLOCK:1]]\n## 光线\n柔光。😀\n'
          '[[PLAN:2]]\n# 方案二\n\n[[BLOCK:1]]\n## 光线\n夜景。')
VISIBLE = ('## 公用说明\n保留产品结构。\n# 方案一\n\n## 光线\n柔光。😀\n'
           '# 方案二\n\n## 光线\n夜景。')


async def test_stream_builds_legacy_save_without_a_model_save_call():
    r, p, h, q = await prompt_case(ordinary_reply=True, size={'aspect_ratio': '3:4', 'resolution': '2K'})
    wire = []

    class Sink(CollectingExecutionSink):
        async def on_block(self, block):
            wire.append(block.copy())
            await super().on_block(block)

    sink = Sink()
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        assert calls == 1
        for i in range(0, len(MARKUP), 3):
            yield StreamChunk(content=MARKUP[i:i+3])
        assert sink.text == VISIBLE and not co.catalog(r.task_execution_state)
        yield StreamChunk(finish_reason='stop')

    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert doc.items[0].blocks[1].text == '## 光线\n柔光。😀\n'
    assert doc.items[1].blocks[1].text == '## 光线\n夜景。'
    assert doc.shared_blocks[0].text == '## 公用说明\n保留产品结构。\n'
    assert sink.text == totals.text == VISIBLE
    shown, = [b for b in blocks if b['type']=='text']
    assert shown['text'] == VISIBLE and shown['content_artifact_id'] == row['artifact_id']
    assert [b['type'] for b in wire] == ['content_delivery_status']
    assert 'text' not in wire[0]
    compiled, _ = compile_all_saved_blocks(r.task_execution_state, 'generate_image', {}, ref(row, 2))
    assert '夜景。' in compiled['prompt'] and '柔光。' not in compiled['prompt']
    assert compiled['aspect_ratio'] == '3:4' and compiled['resolution'] == '2K'


async def test_plan_options_can_be_submitted_alongside_marked_reply():
    r, p, h, q = await prompt_case(ordinary_reply=True)
    arguments = {'reply_text': True, 'document': {'items': [
        {'title': '第一', 'options': {'aspect_ratio': '3:4'}},
        {'title': '第二', 'options': {'aspect_ratio': '4:3'}},
    ]}, 'delivery_complete': True}

    async def model(**kwargs):
        tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == co.SAVE)
        Draft202012Validator(tool['parameters']).validate(arguments)
        yield StreamChunk(content=MARKUP)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='metadata', name=co.SAVE,
                                                    arguments_delta=json.dumps(arguments))])
        yield StreamChunk(finish_reason='tool_calls')

    sink, _, _ = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert [item.options['aspect_ratio'] for item in doc.items] == ['3:4', '4:3']
    assert sink.text == VISIBLE


@pytest.mark.parametrize('bad', ['[[PLAN:3]]', '[[PLAN:1]]', '[[PLAN:x]]'])
async def test_invalid_boundaries_keep_visible_prose_without_registering(bad):
    r, p, h, q = await prompt_case(ordinary_reply=True)

    async def model(**kwargs):
        yield StreamChunk(content=MARKUP.replace('[[PLAN:2]]', bad))
        yield StreamChunk(finish_reason='stop')

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert sink.text == VISIBLE
    assert not co.catalog(r.task_execution_state)
    assert blocks[0]['content_incomplete']


async def test_checkpoint_resume_registers_same_marked_reply():
    from services.conversation_commands import SafePoint
    r, p, h, q = await prompt_case(ordinary_reply=True)
    sink = CollectingExecutionSink()
    blocks = []
    sampled = 0
    paused = False

    async def checkpoint(point, payload):
        nonlocal paused
        if point is SafePoint.BEFORE_TOOL and not paused:
            paused = True
            raise RuntimeError('interrupt before save')
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint

    async def model(**kwargs):
        nonlocal sampled
        sampled += 1
        assert sampled == 1
        yield StreamChunk(content=MARKUP)
        yield StreamChunk(finish_reason='stop')

    with pytest.raises(RuntimeError, match='interrupt before save'):
        await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    assert sink.text == VISIBLE and not co.catalog(r.task_execution_state)
    _, blocks, totals = await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    row, = co.catalog(r.task_execution_state)
    assert sink.text == totals.text == VISIBLE
    shown, = [block for block in blocks if block['type'] == 'text']
    assert shown['content_artifact_id'] == row['artifact_id']


async def test_truncated_marker_continues_without_replaying_display():
    r, p, h, q = await prompt_case(ordinary_reply=True)
    cut = MARKUP.index('[[PLAN:2]]') + len('[[PLA')
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            yield StreamChunk(content=MARKUP[:cut])
            yield StreamChunk(finish_reason='length')
        else:
            assert rounds == 2 and kwargs['tools'] == []
            assert kwargs['enable_builtin_tools'] is False and 'tool_choice' not in kwargs
            # A stray provider call during this text-only turn cannot become a tool request.
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='stray', name='web_search',
                                                        arguments_delta='{}')])
            yield StreamChunk(content=MARKUP[cut:])
            yield StreamChunk(finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()
    assert sink.text == totals.text == VISIBLE
    assert len([part for part in blocks if part['type'] == 'text']) == 1


def test_reserved_lines_inside_code_fences_are_original_text():
    source = '[[PLAN:1]]\n# 方案\n[[BLOCK:1]]\n## 文本\n```text\n[[PLAN:2]]\n```\n'
    for step in (1, 5, len(source)):
        parser = ReplyDocument()
        visible = ''.join(parser.feed(source[i:i+step]) for i in range(0, len(source), step))
        visible += parser.feed('', final=True)
        assert visible == '# 方案\n## 文本\n```text\n[[PLAN:2]]\n```\n'
        document = parser.completed()
        item, = document['items']
        assert item['title'] == '方案'
        assert item['blocks'][1]['title'] == '文本'
        assert item['blocks'][1]['text'].endswith('[[PLAN:2]]\n```\n')


def test_a_plan_without_a_block_marker_is_incomplete():
    parser = ReplyDocument()
    reply = '# 方案\n漏发了板块开始标记。'
    assert parser.feed('[[PLAN:1]]\n' + reply, final=True) == reply
    assert parser.completed() is None


async def test_existing_metadata_repair_does_not_replace_marked_reply():
    from services.task_execution.save_parameter_repair import read
    r, p, h, q = await prompt_case(ordinary_reply=True)
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            yield StreamChunk(content=MARKUP)
            args = {'reply_text': True, 'document': {'items': [
                {'options': {'aspect_ratio': 'invalid'}}, {}
            ]}}
        else:
            repair = read(r, q)
            assert rounds == 2 and repair['display_text'] == VISIBLE
            args = {'repair': {'proposal_ref': repair['proposal_ref'], 'patches': [
                {'op': 'set', 'path': '/document/items/0/options', 'value': {'aspect_ratio': '3:4'}},
            ]}}
            yield StreamChunk(content='这轮只修复参数。')
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='register', name=co.SAVE,
                                                    arguments_delta=json.dumps(args))])
        yield StreamChunk(finish_reason='tool_calls')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    assert doc.items[0].options['aspect_ratio'] == '3:4'
    assert sink.text == totals.text == VISIBLE
    assert [b['text'] for b in blocks if b['type'] == 'text'] == [VISIBLE]


async def test_metadata_before_body_is_reused_after_provider_text_only_retry():
    r, p, h, q = await prompt_case(ordinary_reply=True)
    args = {'reply_text': True, 'document': {'items': [
        {'options': {'aspect_ratio': '3:4'}}, {'options': {'aspect_ratio': '4:3'}}
    ]}}
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='metadata-first', name=co.SAVE,
                                                        arguments_delta=json.dumps(args))])
            yield StreamChunk(finish_reason='tool_calls')
        else:
            assert rounds == 2 and kwargs['tools'] == []
            assert kwargs['enable_builtin_tools'] is False and 'tool_choice' not in kwargs
            # A stray provider call during this text-only turn cannot become a tool request.
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='stray', name='web_search',
                                                        arguments_delta='{}')])
            yield StreamChunk(content=MARKUP)
            yield StreamChunk(finish_reason='stop')

    sink, _, _ = await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, doc, _ = co.load(r.task_execution_state, ref(row))
    h._execute_tool_calls.assert_not_awaited()
    assert [i.options['aspect_ratio'] for i in doc.items] == ['3:4', '4:3']
    assert sink.text == VISIBLE


async def test_marked_document_can_be_read_and_revised_via_existing_tools(monkeypatch):
    from services.handlers.chat import content_tools
    from tests.model_update_fixtures import call
    from tests.semantic_fixtures import content_followup_window, semantic_request
    from tests.test_model_directed_loop import execute

    r, p, h, q = await prompt_case(ordinary_reply=True)

    async def model(**kwargs):
        yield StreamChunk(content=MARKUP)
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(r, p, h, q, model)
    row, = co.catalog(r.task_execution_state)
    _, original, second = co.load(r.task_execution_state, ref(row, 2))
    selected = second.blocks[1]
    q = content_followup_window(r, p, q, '修改方案二的光线，其他内容保留。')
    monkeypatch.setattr(content_tools, 'check_source_scope', lambda *_: None)
    h.db = None
    await execute(r, p, h, q, [call(content_tools.READ, {'content_source': {
        'artifact_id': row['artifact_id'], 'plan_id': second.id}}, 'read-marked-second')])
    read = json.loads(p.messages[-1]['content'])
    assert read['ok'] and read['items'][0]['id'] == second.id
    p.content_controls_available = True
    p.model_visible_tools = {}
    p.content_visible_tools = {co.SAVE: content_tools.model_tools([co.save_schema(r)],
        revise_saved=True, saved_text_available=True)[0]['function']}
    q = semantic_request(q, 'write', content_change='body')
    await execute(r, p, h, q, [call(co.SAVE, {'base': {'artifact_id': row['artifact_id'], 'revision': row['revision']},
        'updates': [{'plan_id': second.id, 'item': {'block_ops': [
            {'op': 'replace', 'block_id': selected.id, 'text': '## 光线\n柔和暖光。'}
        ]}}]}, 'edit-marked-second')])
    assert json.loads(p.messages[-1]['content'])['ok'], p.messages[-1]
    latest, = co.catalog(r.task_execution_state)
    _, revised, updated = co.load(r.task_execution_state, ref(latest, 2))
    assert revised.items[0] == original.items[0]
    assert updated.id == second.id and updated.blocks[1].id == selected.id
    assert updated.blocks[1].text == '## 光线\n柔和暖光。'


def test_image_plan_markers_bind_semantic_roles_without_requiring_any_visible_heading():
    from services.task_execution.reply_content_source import ReplyDocument

    template = ('[[SHARED:1:input]]\n禁止印水印。\n[[PLAN:1]]\n不固定的标题\n'
                '[[BLOCK:1:input]]\n一件白色产品，窗边自然光。\n'
                '[[BLOCK:2:display]]\n别的配色留给下一版。')
    parser = ReplyDocument(image_plan=True)
    visible = ''.join(parser.feed(char) for char in template) + parser.feed('', final=True)
    assert '[[' not in visible and '别的配色留给下一版。' in visible
    result = parser.completed()
    assert [b['purpose'] for b in result['items'][0]['blocks']] == ['display', 'input', 'display']
    assert result['shared_blocks'][0]['purpose'] == 'input'


@pytest.mark.parametrize('review', [False, True, 'plan_facts'])
async def test_text_only_summary_and_private_review_keep_distinct_invalid_call_handling(review):
    from services.handlers.chat.execution_engine import _read_turn
    from services.handlers.chat.stream_session import StreamTotals

    r, p, h, q = await prompt_case(ordinary_reply=True)
    p.empty_output_retried = True
    p.stream_kwargs = {'tool_choice': 'required', 'enable_builtin_tools': True}

    async def model(**kwargs):
        assert kwargs['tools'] == [] and not kwargs['enable_builtin_tools']
        assert 'tool_choice' not in kwargs
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='stray', name='web_search',
                                                    arguments_delta='{}')])
        yield StreamChunk(finish_reason='tool_calls')

    p.adapter.stream_chat = model
    _, _, calls, _ = await _read_turn(p, p.core_tools, r.cancellation_event,
        CollectingExecutionSink(), StreamTotals(), [], r, request=q, task_review=review)
    # Private review sees protocol violations to reject the verdict, never to execute them.
    assert [c['name'] for c in calls] == (['web_search'] if review else [])
    h._execute_tool_calls.assert_not_awaited()
