"""The same draft/rules can be corrected once, with one committed result."""
import copy
import json
from dataclasses import replace

import pytest
from schemas.message import TextPart
from services.adapters.types import StreamChunk
from services.task_execution import content_objects as co
from services.task_execution.content_output_repair import KEY, current, arm
from services.handlers.chat.execution_sink import CollectingExecutionSink
from tests.test_content_objects import case, run_content_loop, ref
from tests.test_skill_runtime import Source, item, state, activate
from tests.semantic_fixtures import semantic_request


async def setup():
    r, p, h, q = case()
    source = Source([item('audit-report', tools=(), output_contract={'sections': [
        {'heading': 'Scope'}, {'heading': 'Result'}]})], body='Write Scope and Result, each with substantive text.')
    skills = state(source, turn_id=r.turn_id)
    await skills.initialize()
    assert (await skills.activate(activate('audit-report')))['ok']
    r.skill_runtime = skills
    p.adapter.provider = 'dashscope'
    p.adapter.model_id = 'qwen3.8-flash'
    q = semantic_request(replace(q, content=[TextPart(text='Write one audit report, no external actions.')]), 'write')
    return r, p, h, q


def wire(valid):
    return json.dumps({'shared_blocks': [], 'items': [{'blocks': [
        {'markdown': '## Scope\nOriginal scope.', 'purpose': 'display'},
        {'markdown': ('## Result\n' if valid else '') + 'Original conclusion.', 'purpose': 'display'},
    ]}]})


@pytest.mark.parametrize('transport', ['collecting', 'websocket'])
async def test_one_correction_saves_only_validated_replacement_with_original_rules(transport):
    r, p, h, q = await setup()
    sink = CollectingExecutionSink()
    if transport == 'websocket':
        from unittest.mock import AsyncMock
        from services.handlers.chat.execution_sink import WebSocketExecutionSink
        from tests.test_chat_execution_sink import _WebSocket
        sink = WebSocketExecutionSink(task_id=r.task_id, conversation_id=r.conversation_id,
            message_id='assistant', user_id=q.user_id, model_id='test', websocket=_WebSocket(),
            save_content=AsyncMock(), save_blocks=AsyncMock())
    calls = []

    async def model(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        assert len(calls) <= 2
        if len(calls) == 2:
            prompt = '\n'.join(str(m['content']) for m in kwargs['messages'])
            assert '一次正文纠错' in prompt and '缺少必需章节：Result' in prompt
            assert '$.document.items[0]' in prompt and 'Original conclusion.' in prompt
            assert kwargs['response_format'] == calls[0]['response_format']
            assert not co.catalog(r.task_execution_state)
            original = sink.text
        yield StreamChunk(content=wire(len(calls) == 2))
        if len(calls) == 2:
            assert sink.text == original  # No unvalidated correction is exposed.
        yield StreamChunk(finish_reason='stop')

    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    assert len(calls) == 2
    row, = co.catalog(r.task_execution_state)
    _, document, _ = co.load(r.task_execution_state, ref(row))
    expected = '## Scope\nOriginal scope.\n\n## Result\nOriginal conclusion.'
    assert co.render(document) == sink.text == totals.text == expected
    text_blocks = [b for b in blocks if b['type'] == 'text']
    assert len(text_blocks) == 1 and text_blocks[0]['content_artifact_id'] == row['artifact_id']
    assert text_blocks[0]['content_replaces_delivery_id'] != text_blocks[0]['content_delivery_id']
    assert current(r, q)['status'] == 'validated'
    h._execute_tool_calls.assert_not_awaited()


async def test_second_failure_stops_without_third_model_or_saved_result():
    r, p, h, q = await setup()
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        assert calls <= 2
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='stop')

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert calls == 2 and not co.catalog(r.task_execution_state)
    assert current(r, q)['status'] == 'exhausted'
    assert sink.text.count('Original conclusion.') == 1
    assert any('缺少必需章节：Result' in b.get('text', '') for b in blocks)
    h._execute_tool_calls.assert_not_awaited()


async def test_budget_is_scoped_to_current_input_and_not_reset_by_progress():
    r, p, h, q = await setup()
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(r, p, h, q, model)
    assert not arm(r, q)
    assert r.checkpoint_base[KEY]['status'] == 'exhausted'
    assert calls == 2


def test_replacement_rejects_committed_drafts_and_late_old_chunks():
    from services.handlers.chat.content_stream import upsert
    old = {'type': 'text', 'text': 'draft', 'content_delivery_id': 'content-delivery:task:turn:1', 'content_append_only': True}
    new = {'type': 'text', 'text': 'corrected', 'content_delivery_id': 'content-delivery:task:turn:2',
           'content_replaces_delivery_id': old['content_delivery_id']}
    blocks = [old.copy()]
    assert upsert(blocks, new, 'draft') == 'corrected'
    assert upsert(blocks, old, 'corrected') == 'corrected' and blocks == [new]
    blocks = [{**old, 'content_artifact_id': 'saved'}]
    assert upsert(blocks, new, 'draft') == 'draft' and len(blocks) == 1


async def test_uncertain_correction_after_checkpoint_never_resamples_on_resume():
    from services.conversation_commands import SafePoint
    r, p, h, q = await setup()
    calls = 0
    interrupted = False

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='stop')

    async def checkpoint(point, payload):
        nonlocal interrupted
        record = current(r, q)
        if point is SafePoint.BEFORE_MODEL and record and record['status'] == 'running' and not interrupted:
            interrupted = True
            raise RuntimeError('simulated lost correction boundary')
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint
    sink = CollectingExecutionSink()
    blocks = []
    with pytest.raises(RuntimeError, match='lost correction boundary'):
        await run_content_loop(r, p, h, q, model, sink=sink, blocks=blocks)
    assert calls == 1 and current(r, q)['status'] == 'running'
    await run_content_loop(r, p, h, q, model, sink=sink, blocks=blocks)
    assert calls == 1 and not co.catalog(r.task_execution_state)


async def test_budget_exhaustion_cannot_open_an_extra_correction_call():
    from services.agent.execution_budget import ExecutionBudget
    r, p, h, q = await setup()
    p.budget = ExecutionBudget(max_turns=1, max_wall_time=60, wrap_up_turns_reserved=0)
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(r, p, h, q, model)
    assert calls == 1 and not co.catalog(r.task_execution_state)


@pytest.mark.parametrize('first', ['not valid JSON', '{"shared_blocks": [], "items": "wrong type"}'])
async def test_syntax_and_schema_failures_receive_one_correction(first):
    r, p, h, q = await setup()
    calls = []

    async def model(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            feedback = next(m['content'] for m in kwargs['messages'] if isinstance(m.get('content'), str)
                            and m['content'].startswith('[一次正文纠错]'))
            data = json.loads(feedback.split('\n')[-1])
            assert first == data['original_draft'] and data['issues']
        yield StreamChunk(content=first if len(calls) == 1 else wire(True))
        yield StreamChunk(finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(calls) == 2 and len(co.catalog(r.task_execution_state)) == 1
    assert sink.text == totals.text and sink.text.count('Original conclusion.') == 1


async def test_refusal_is_not_retried():
    r, p, h, q = await setup()
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='content_filter')

    await run_content_loop(r, p, h, q, model)
    assert calls == 1 and not co.catalog(r.task_execution_state)
    assert current(r, q) is None


async def test_other_owner_and_mutated_binding_cannot_reuse_correction():
    from services.task_execution.contracts import TaskError
    from services.task_execution.content_output_repair import ready
    r, p, h, q = await setup()

    async def model(**kwargs):
        yield StreamChunk(content=wire(False))
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(r, p, h, q, model)
    saved = current(r, q)
    old_turn = r.turn_id
    r.turn_id = 'another-turn'
    assert current(r, q) is None and ready(r, q) is None
    r.turn_id = old_turn
    saved['binding']['failure']['output_bindings'] = []
    with pytest.raises(TaskError, match='CONTENT_OUTPUT_REPAIR_CHANGED'):
        current(r, q)


@pytest.mark.parametrize('failure_kind', ['mixed_clarification', 'wrong_count', 'missing_input'])
async def test_image_plan_boundary_errors_correct_once(failure_kind):
    from services.task_execution import request_resolution as rr
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    r, p, h, q = await setup()
    anchor = str(r.task_bootstrap.input_message_id)
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': anchor, 'requests': [], 'catalog_version': 2, 'image_reference_version': 1}
    rr.freeze_frame(r, q, ImageRequestContext(image_plan=True,
        target=rr.Target(kind='current', basis='current_input'), focus='current_request'), 'write', image_count=1)
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        doc = json.loads(wire(True))
        doc['items'][0]['blocks'][1]['purpose'] = 'input'
        if calls == 1:
            if failure_kind == 'mixed_clarification':
                doc['clarification'] = '无'
            elif failure_kind == 'wrong_count':
                doc['items'].append(copy.deepcopy(doc['items'][0]))
            else:
                doc['items'][0]['blocks'][1]['purpose'] = 'display'
        else:
            reason = {'mixed_clarification': '不能与方案正文同时提交', 'wrong_count': 'maxItems',
                      'missing_input': '缺少purpose=input'}[failure_kind]
            assert any(reason in str(m.get('content')) for m in kwargs['messages'])
        yield StreamChunk(content=json.dumps(doc))
        yield StreamChunk(finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert calls == 2 and len(co.catalog(r.task_execution_state)) == 1
    assert sink.text == totals.text and sink.text.count('Original conclusion.') == 1
    h._execute_tool_calls.assert_not_awaited()


async def test_validated_correction_resumes_saving_without_another_model_call():
    from services.conversation_commands import SafePoint
    r, p, h, q = await setup()
    calls = 0
    interrupted = False

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        assert calls <= 2
        yield StreamChunk(content=wire(calls == 2))
        yield StreamChunk(finish_reason='stop')

    async def checkpoint(point, payload):
        nonlocal interrupted
        record = current(r, q)
        if point is SafePoint.BEFORE_TOOL and record and record['status'] == 'validated' and not interrupted:
            interrupted = True
            raise RuntimeError('simulated interruption before saving correction')
        return {'outcome': 'saved'}

    r._replay_checkpoint_callback = checkpoint
    sink = CollectingExecutionSink()
    blocks = []
    with pytest.raises(RuntimeError, match='before saving correction'):
        await run_content_loop(r, p, h, q, model, sink=sink, blocks=blocks)
    assert calls == 2 and current(r, q)['status'] == 'validated'
    await run_content_loop(r, p, h, q, model, sink=sink, blocks=blocks)
    assert calls == 2 and len(co.catalog(r.task_execution_state)) == 1
    assert len([b for b in blocks if b['type'] == 'text']) == 1
    assert sink.text.count('Original conclusion.') == 1
