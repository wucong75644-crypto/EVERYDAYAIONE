"""The public projection is the only assistant prose visible outside its model turn."""
import asyncio

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat.execution_engine import _assistant_tool_message, _read_turn, _run_loop
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.public_output import CONTRACT, OPEN
from services.handlers.chat.stream_session import StreamTotals
from services.handlers.chat_context.content_extractors import extract_oai_messages_from_content
from services.task_execution.model_directed import record_calls
from services.task_execution.reducer import complete_step, register_artifacts
from services.tools import ToolCall
from services.tools.catalog import build_capability_catalog
from tests.test_model_directed_loop import case
from tests.test_task_execution_reducer import artifact
from tests.tool_runtime_support import sampled_attempt


@pytest.mark.asyncio
@pytest.mark.parametrize('timing', ['before', 'same', 'after'])
@pytest.mark.parametrize('frame', [True, False])
async def test_tool_boundary_separates_private_draft_from_public_progress(timing, frame):
    runtime, prepared, _, _ = case()
    sink, totals, blocks = CollectingExecutionSink(), StreamTotals(), []
    note = '公开说明。'
    visible = note if frame else ''
    prepared.public_reply_contract = True
    prepared.stream_kwargs = {}

    async def stream(**kwargs):
        assert kwargs['messages'][-1]['content'] == CONTRACT
        attempt = sampled_attempt(kwargs['tools'])
        call = ToolCallDelta(index=0, id='read', name='file_search', arguments_delta='{}')
        yield StreamChunk(attempt_context=attempt, content='private-draft\n')
        assert not sink.text and not totals.text and not blocks
        if timing == 'after':
            yield StreamChunk(attempt_context=attempt, tool_calls=[call])
        if frame:
            yield StreamChunk(attempt_context=attempt, content=OPEN[:-1])
        yield StreamChunk(attempt_context=attempt, content=(OPEN[-1] + '\n' if frame else '') + note,
                          tool_calls=[call] if timing == 'same' else None)
        assert sink.text == visible
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls',
                          tool_calls=[call] if timing == 'before' else None)

    prepared.adapter.stream_chat = stream
    text, _, calls, _ = await _read_turn(prepared, prepared.core_tools, asyncio.Event(), sink, totals, blocks, runtime)
    assert len(calls) == 1 and calls[0]['name'] == 'file_search'
    assert text == sink.text == totals.text == visible
    assert [b['type'] for b in blocks] == (['text', 'tool_step'] if frame and timing != 'after' else ['tool_step'])
    history = _assistant_tool_message(text, calls)
    assert history['content'] == (visible or None)
    assert history['tool_calls'][0]['id'] == blocks[-1]['tool_call_id']
    assert 'private-draft' not in str((history, blocks, sink.blocks, prepared.messages))
    assert CONTRACT not in str(prepared.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize('task', [True, False])
@pytest.mark.parametrize('framed_retry', [True, False])
@pytest.mark.parametrize('initial', ['private-draft', ''])
async def test_missing_public_answer_retries_once_without_tools(task, framed_retry, initial):
    runtime, prepared, handler, request = case()
    if task:
        saved = ToolCall('report', 'save_task_text', {'text': 'report'})
        state = record_calls(None, runtime.task_bootstrap, [saved], build_capability_catalog())
        step = state.steps[0].id
        state = register_artifacts(state, [artifact(state, step)])
        runtime.task_execution_state = complete_step(state, step, [step])
    prepared.public_reply_contract = True
    prepared.stream_kwargs = {}
    requests = []
    text = '用户要求的分析和理由：<span data-color="blue">示例</span>'
    sink, totals, blocks = CollectingExecutionSink(), StreamTotals(), []

    async def stream(**kwargs):
        requests.append(kwargs)
        assert len(requests) <= 2
        assert kwargs['messages'][-1]['content'] == CONTRACT
        assert 'private-draft' not in str(kwargs['messages'])
        if len(requests) == 2:
            assert kwargs['tools'] == [] and not kwargs['enable_builtin_tools']
        framed = framed_retry and len(requests) == 2
        if initial:
            yield StreamChunk(thinking_content='independent-thinking')
        yield StreamChunk(content=OPEN + '\n' + text if framed else initial,
                          finish_reason='stop', completion_tokens=5)

    prepared.adapter.stream_chat = stream
    await _run_loop(handler=handler, request=request, prepared=prepared, cancellation_event=runtime.cancellation_event,
                    sink=sink, totals=totals, blocks=blocks, runtime=runtime)
    assert len(requests) == 2
    handler._execute_tool_calls.assert_not_awaited()
    assert totals.usage['completion_tokens'] == 10
    assert totals.thinking == sink.thinking == ('independent-thinking' if initial else '')
    assert sum(b['type'] == 'thinking' for b in blocks) == int(bool(initial))
    assert 'private-draft' not in str((sink.text, sink.blocks, blocks, totals, prepared.messages))
    assert CONTRACT not in str(prepared.messages)
    history = extract_oai_messages_from_content(blocks, 'assistant')
    assert 'private-draft' not in str(history)
    if framed_retry:
        assert sink.text == totals.text == text
        assert any(m['content'] == text for m in history)
    else:
        assert any(b.get('content_incomplete') for b in blocks)


@pytest.mark.asyncio
async def test_private_draft_cannot_turn_a_search_receipt_into_a_final_answer():
    runtime, prepared, _, _ = case()
    prepared.public_reply_contract = True
    prepared.stream_kwargs = {}
    sink, totals, blocks = CollectingExecutionSink(), StreamTotals(), []

    async def stream(**kwargs):
        yield StreamChunk(builtin_tool_event={
            'id': 'search1', 'name': 'web_search', 'status': 'completed',
            'sources': [{'title': 'source', 'url': 'https://example.invalid/'}],
        })
        yield StreamChunk(content='private-draft', finish_reason='stop')

    prepared.adapter.stream_chat = stream
    text, _, _, _ = await _read_turn(prepared, [], asyncio.Event(), sink, totals, blocks, runtime)
    assert text == totals.text == sink.text == ''
    assert prepared.public_reply_missing
    assert len(blocks) == 1 and blocks[0]['output'] == 'https://example.invalid/'


@pytest.mark.asyncio
async def test_existing_image_delivery_survives_text_boundary_and_replay(monkeypatch):
    from tests.test_existing_image_delivery import scenario

    runtime, prepared, handler, request, _, image = scenario(monkeypatch)
    prepared.public_reply_contract = True
    sink, totals, blocks = CollectingExecutionSink(), StreamTotals(), []
    for _ in range(2):
        await _run_loop(handler=handler, request=request, prepared=prepared, cancellation_event=runtime.cancellation_event,
                        sink=sink, totals=totals, blocks=blocks, runtime=runtime)
    assert [b['url'] for b in blocks if b['type'] == 'image'] == [image['url']]
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('framed', [True, False])
async def test_budget_summary_obeys_the_same_public_boundary(framed):
    from services.handlers.chat.execution_engine import _apply_budget_stop

    _, prepared, _, _ = case()
    prepared.public_reply_contract = True
    prepared.progress_stop_reason = '已停止重复读取。'
    sink, totals, blocks = CollectingExecutionSink(), StreamTotals(), []

    async def stream(**kwargs):
        assert not kwargs['tools'] and not kwargs['enable_builtin_tools']
        assert any(m['content'] == CONTRACT for m in kwargs['messages'])
        yield StreamChunk(content='private-draft\n')
        if framed:
            yield StreamChunk(content=OPEN + '\n已找到资料。')

    prepared.adapter.stream_chat = stream
    await _apply_budget_stop(prepared, totals, blocks, sink)
    assert totals.text == ('已找到资料。' if framed else prepared.progress_stop_reason)
    assert 'private-draft' not in str((sink.blocks, totals, blocks, prepared.messages))


@pytest.mark.asyncio
@pytest.mark.parametrize('response', ['silent', 'public', 'unframed'])
async def test_image_completion_keeps_silent_ack_distinct_from_unframed_draft(response):
    from dataclasses import replace
    from uuid import UUID, uuid4

    from services.handlers.chat.execution_engine import _IMAGE_DELIVERY_COMPLETE
    from services.task_execution.contracts import Artifact, ContinuationInput
    from services.task_execution.reducer import digest
    from tests.test_content_objects import run_content_loop
    from tests.test_model_directed_records import operation_state

    bootstrap, state = operation_state('completed')
    runtime, prepared, handler, request = case()
    runtime.task_bootstrap = None
    runtime.task_id = str(uuid4())
    runtime.conversation_id = str(state.conversation_id)
    op = state.operations[0]
    child = UUID(op.receipt_ref.removeprefix('task:'))
    image = Artifact(id='published', kind='image', reference=f'task-image:{child}', source_task_id=child,
                     source_call_id=op.invocation_id, delivery_task_id=UUID(runtime.task_id), step_id=op.step_id,
                     sha256=digest('published'), validations=('artifact.exists',))
    runtime.task_execution_state = complete_step(register_artifacts(state, [image]), op.step_id, [image.id])
    runtime.task_image_completion = ContinuationInput(
        logical_task_id=state.root_task_id, event_id=uuid4(), expected_revision=0,
        conversation_id=state.conversation_id, actor_user_id=state.actor_user_id,
        execution_identity=state.execution_identity, source_message_ids=state.source_message_ids,
        base_context_revision=2, event_artifact_ids=(image.id,))
    request = replace(request, task_id=runtime.task_id, conversation_id=runtime.conversation_id,
                      user_id=str(bootstrap.actor_user_id))
    prepared.public_reply_contract = True
    rounds = []

    async def stream(**kwargs):
        rounds.append(kwargs)
        assert kwargs['messages'][-1]['content'] == CONTRACT
        assert 'private-draft' not in str(kwargs['messages'])
        assert any(_IMAGE_DELIVERY_COMPLETE in str(m['content']) for m in kwargs['messages'])
        if response == 'silent':
            yield StreamChunk(content=_IMAGE_DELIVERY_COMPLETE[:5])
            yield StreamChunk(content=_IMAGE_DELIVERY_COMPLETE[5:], finish_reason='stop')
        elif response == 'unframed' and len(rounds) == 1:
            yield StreamChunk(content='private-draft', finish_reason='stop')
        else:
            yield StreamChunk(content='private-draft\n' + OPEN + '\n追加文案', finish_reason='stop')

    sink, blocks, totals = await run_content_loop(runtime, prepared, handler, request, stream)
    assert len(rounds) == (2 if response == 'unframed' else 1)
    if response == 'unframed':
        assert rounds[-1]['tools'] == [] and not rounds[-1]['enable_builtin_tools']
    assert sink.text == totals.text == ('' if response == 'silent' else '追加文案')
    assert 'private-draft' not in str((blocks, sink.blocks, prepared.messages))
    handler._execute_tool_calls.assert_not_awaited()
