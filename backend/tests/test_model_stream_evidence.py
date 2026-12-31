"""Replay protocol frames through the actual adapters and gateway with local transports."""
import hashlib
import json

import httpx
import pytest

from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.adapters.kie.chat_adapter import KieChatAdapter
from services.adapters.kie.client import KieClient
from services.agent.observability.model_request import (
    capture_requests, checkpoint_requests, record_request, record_responses_event,
)
from tests.test_dashscope_responses import SEARCH, terminal
from tests.test_model_gateway_retry import setup


def transport(events):
    data = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events)
    return httpx.AsyncClient(base_url='https://offline.invalid', transport=httpx.MockTransport(
        lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=data)))


def summary(text, parts=1):
    return dict(parts=parts, chars=len(text), sha256=hashlib.sha256(text.encode()).hexdigest())


@pytest.mark.asyncio
@pytest.mark.parametrize('snapshots_only', [True, False])
async def test_responses_final_snapshot_and_delta_are_separate_evidence(snapshots_only):
    model = 'qwen3.8-flash'
    adapter = DashScopeChatAdapter(api_key='offline-test', model=model)
    text, thought = '私密回答-private', '私密摘要-private'
    items = [
        {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': thought}]},
        {'type': 'message', 'content': [{'type': 'output_text', 'text': text}]},
    ]
    events = [] if snapshots_only else [
        {'type': 'response.reasoning_summary_text.delta', 'output_index': 0, 'delta': thought},
        {'type': 'response.output_text.delta', 'output_index': 1, 'delta': text[:2]},
        {'type': 'response.output_text.delta', 'output_index': 1, 'delta': text[2:]},
        {'type': 'response.output_text.done', 'output_index': 1, 'text': text},
        {'type': 'response.output_item.done', 'output_index': 1, 'item': items[1]},
    ]
    events.append(terminal(items))
    adapter._client = transport(events)
    session, *_ = setup(adapter, models=(model, 'qwen3.8-max'))
    try:
        with capture_requests(rows := []):
            chunks = [chunk async for chunk in session.stream_chat(
                messages=[{'role': 'user', 'content': 'private input'}], tools=[SEARCH],
                enable_builtin_tools=True, thinking_mode='disabled', reasoning_effort='low')]
    finally:
        await session.close()
    assert ''.join(c.content or '' for c in chunks) == text
    assert ''.join(c.thinking_content or '' for c in chunks) == thought
    state = {}
    checkpoint_requests(state, rows, 5, 'disabled', 'low')
    h, = state['_model_wire_history_v1']
    assert (h['round'], h['wire_index'], h['model']) == (5, 0, model)
    assert h['requested_mode'] == 'disabled' and h['requested_effort'] == 'low'
    assert h['reasoning'] == {'effort': 'none'}
    evidence = h['stream']
    assert evidence['responses_events'] == len(events)
    assert evidence['gateway_chunks'] == len(chunks)
    assert evidence['terminal'] == {'text': summary(text), 'thinking': summary(thought)}
    assert evidence['gateway']['thinking'] == summary(thought)
    if snapshots_only:
        assert 'delta' not in evidence and evidence['gateway']['text'] == summary(text)
    else:
        assert evidence['delta'] == evidence['gateway']
        assert evidence['delta']['text'] == summary(text, 2)
        assert evidence['text_done']['text'] == evidence['item_done']['text'] == summary(text)
    assert 'private' not in json.dumps(state)


@pytest.mark.asyncio
async def test_other_responses_transport_observes_same_protocol():
    adapter = KieChatAdapter(KieClient('test'), 'gpt-5-6-luna')
    adapter.client._client = transport([
        {'type': 'response.output_text.delta', 'delta': 'private fragment'},
        terminal(usage={'input_tokens': 6, 'output_tokens': 3}),
    ])
    session, *_ = setup(adapter, models=(adapter.model_id, 'qwen3.8-flash'))
    try:
        with capture_requests(rows := []):
            chunks = [c async for c in session.stream_chat(
                messages=[{'role': 'user', 'content': 'private input'}], reasoning_effort='medium')]
    finally:
        await session.close()
    assert chunks[-1].completion_tokens == 3
    row, = rows
    stream = row['stream']
    assert stream['delta'] == stream['gateway'] == {'text': summary('private fragment')}
    assert 'private' not in json.dumps(rows)


@pytest.mark.asyncio
async def test_gateway_retry_never_attaches_chunks_to_failed_attempt():
    from tests.test_attempt_tools import dash
    first = dash([], 'qwen3.8-flash', status=503)
    second = dash([], 'deepseek-v4-pro')
    session, *_ = setup(first, second, models=(first.model_id, second.model_id))
    try:
        with capture_requests(rows := []):
            chunks = [c async for c in session.stream_chat(messages=[{'role': 'user', 'content': 'hi'}])]
    finally:
        await session.close()
    state = {}
    checkpoint_requests(state, rows, 0, None, None)
    failed, success = state['_model_wire_history_v1']
    assert failed['wire_index'] == 0 and failed['stream'] is None
    assert success['wire_index'] == 1 and success['stream']['gateway']['text'] == summary('ok')
    assert 'responses_events' not in success['stream']
    assert chunks[0].attempt_context.attempt_id == rows[1]['attempt_id']


def test_capture_limit_unknown_events_and_reasoning_metadata_stay_private():
    with capture_requests(rows := []):
        for i in range(9):
            record_request({'reasoning': {'effort': 'low', 'summary': 'private'}}, 'test')
            record_responses_event({'type': 'private-event-name', 'delta': 'private'})
            record_responses_event({'type': 'response.output_text.delta', 'delta': str(i)})
    assert len(rows) == 8
    assert rows[-1]['stream']['delta']['text'] == summary('7')
    assert 'private' not in json.dumps(rows)
