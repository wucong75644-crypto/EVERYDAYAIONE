"""Public control hints follow the offer. Source receipts and authored text stay intact."""
import copy
import json

import pytest

from services.handlers.chat import content_tools as ct
from services.handlers.chat.existing_image_delivery import recovery_context
from services.task_execution import image_history
from services.task_execution.reference_boundary import ModelReferenceBoundary, for_runtime
from tests.test_image_selection_readiness import old_image
from tests.test_image_history import case
from tests.test_chat_gateway_retry_integration import environment


def pair(name, output):
    return [{'role': 'assistant', 'tool_calls': [{'id': 'source', 'type': 'function',
            'function': {'name': name, 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'source', 'content': json.dumps(output, ensure_ascii=False)}]


@pytest.mark.parametrize('available', [True, False])
def test_cached_page_projection(monkeypatch, available):
    runtime, handler, request, context, _ = case(monkeypatch, images=1)
    for _ in range(2):
        page = image_history.page(handler, request, context, runtime, {'limit': 1})
    messages = pair(image_history.TOOL, page)
    original = copy.deepcopy(messages)
    boundary = for_runtime(runtime)
    wire, _ = boundary.model_input(messages, [ct.READ_SCHEMA] if available else [])
    image = json.loads(wire[1]['content'])['images'][0]
    assert image['requires_view_before_selection'] and image['reference'] == page['images'][0]['reference']
    assert ('read_conversation_text' in str(image)) is available
    assert 'list_conversation_images' not in wire[-1]['content']
    assert original == messages


def test_wrapped_recovery_preserves_source_without_unavailable_next_step():
    runtime, _, _, request, _ = old_image()
    context = recovery_context(runtime, request, [])
    row = {'role': 'system', '_host_context_kind': 'existing_image_delivery', 'content': context}
    wire, _ = for_runtime(runtime).model_input([row], [])
    assert 'requires_view_before_selection' in wire[0]['content']
    assert 'read_conversation_text' not in wire[0]['content']
    assert 'list_conversation_images' not in wire[0]['content']


def test_removed_reader_keeps_revision_requirement_and_authored_data():
    error = {'code':'CONTENT_READ_REQUIRED', 'submission_state':'not_dispatched',
             'recovery': {'action':'read_before_revision', 'tool':ct.READ,
                          'calls':[{'content_source':{'content_ref':'c1','item_index':2}}]}}
    rows = pair('save_task_text', error)
    external = pair('external', error)
    user = {'role':'user', 'content':rows[-1]['content']}
    projected, _ = ModelReferenceBoundary(None).model_input([user, *rows, *external], [])
    assert projected[0] == user and projected[-2:] == external
    body = json.loads(projected[2]['content'])
    assert body['recovery']['action'] == 'read_before_revision'
    assert 'c1' in str(body) and ct.READ not in str(body)


@pytest.mark.parametrize('payload', [{'current_request': 'bad'}, {'current_request': {'recent_requests': None}},
                                     {'images': 3}, {'current_request': {'resolution': 'other'}}])
def test_unrelated_control_payload_remains_byte_identical(payload):
    messages = pair(ct.READ, payload)
    messages[-1]['content'] += ' '
    projected, _ = ModelReferenceBoundary(None).model_input(messages, [])
    assert messages == projected


def test_same_tool_different_form_and_legacy_message():
    legacy = {'ok': True, 'status': 'read_before_revision',
              'message': '保存工具在成功读取所选旧稿后提供。先调用read_conversation_text。',
              'recovery': {'tool': ct.READ, 'calls': [{'content_source': {'content_ref': 'c1'}}]}}
    messages = pair(ct.DISCOVER, legacy)
    offer = [ct.schema(ct.READ, 'only text', {'message_id': {'type': 'string'}}, ['message_id'])]
    projected, _ = ModelReferenceBoundary(None).model_input(messages, offer)
    assert ct.READ not in projected[-1]['content'] and 'c1' in projected[-1]['content']
    assert messages[-1]['content'] == json.dumps(legacy, ensure_ascii=False)


@pytest.mark.parametrize('available', [True, False])
async def test_gateway_retry_keeps_current_host_offer_and_projection(environment, available):
    from schemas.message import TextPart
    from services.adapters.types import StreamChunk
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from tests.test_chat_gateway_retry_integration import make_adapter, A

    first, second = make_adapter(ConnectionError('offline')), make_adapter(StreamChunk(content='ok'))
    environment.configure(first, second)
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='test')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    try:
        facts = {'status': 'read_before_revision',
                 'recovery': {'tool': ct.READ, 'calls': [{'message_id': 'source-id'}]}}
        wire, tools = ModelReferenceBoundary(None).model_input(
            [*prepared.messages, *pair(ct.DISCOVER, facts)], [ct.READ_SCHEMA] if available else [])
        async for _ in prepared.model_gateway.stream_chat(messages=wire, tools=tools):
            pass
        for adapter in (first, second):
            current = adapter.stream_chat.call_args.kwargs
            names = {tool['function']['name'] for tool in current.get('tools') or ()}
            assert (ct.READ in names) is available
            body = current['messages'][-1]['content']
            assert (ct.READ in body) is available and 'source-id' in body
    finally:
        await prepared.model_gateway.close()


def test_legacy_host_slots_and_empty_calls():
    error = {'ok': False, 'code': 'CHAT_IMAGE_HISTORY_CURSOR_INVALID', 'message': '旧指引 list_conversation_images'}
    messages = pair(ct.LIST_IMAGES, error)
    wire, _ = ModelReferenceBoundary(None).model_input(messages, [])
    assert ct.LIST_IMAGES not in wire[-1]['content'] and error['code'] in wire[-1]['content']
    body = {'code': 'CONTENT_BASE_VERSION_CHANGED', 'recovery': {
        'tool': ct.READ, 'calls': [], 'action': 'verify_version_then_read', 'available_content_sources': ['c1']}}
    projected, _ = ModelReferenceBoundary(None).model_input(pair('save_task_text', body), [ct.READ_SCHEMA])
    assert ct.READ not in projected[-1]['content'] and 'c1' in projected[-1]['content']


@pytest.mark.parametrize('status', ['ready', 'check_next_turn'])
async def test_discovery_is_reprojected_on_retry_and_wrap(environment, monkeypatch, status):
    from dataclasses import replace
    from schemas.message import TextPart
    from services.adapters.types import StreamChunk
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.tools import build_legacy_catalog
    from tests.test_chat_gateway_retry_integration import make_adapter, A

    first, second = make_adapter(ConnectionError('offline')), make_adapter(StreamChunk(content='ok'))
    environment.configure(first, second)
    p = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='test')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    acquire = p.model_gateway._acquire_slot
    bounds = iter([None, frozenset()])

    async def wait(*args):
        lease = await acquire(*args)
        p.execution_context = replace(p.execution_context, authorized_tool_names=next(bounds))
        return lease

    monkeypatch.setattr(p.model_gateway, '_acquire_slot', wait)
    messages = pair(ct.DISCOVER, {'ok': True, 'status': status,
                                 'tools': [{'name': 'web_search', 'description': 'stale guidance'}]})
    before = copy.deepcopy(messages)
    tools = [ct.schema(ct.DISCOVER, 'lookup', {})]
    if status == 'ready':
        tools.append(build_legacy_catalog().require('web_search').to_schema())
    try:
        wire, offer = ModelReferenceBoundary(None).model_input(messages, tools)
        async for _ in p.model_gateway.stream_chat(messages=wire, tools=offer):
            pass
        active, removed = [json.loads(a.stream_chat.call_args.kwargs['messages'][-1]['content'])
                           for a in (first, second)]
        assert active['tools'][0]['name'] == 'web_search' and active['status'] == status
        assert 'stale guidance' not in str(active)
        assert not removed['tools'] and removed['historical_status'] == status
        assert 'web_search' not in str(removed)
        from services.agent.stop_policy import synthesize_wrap_up
        mock = make_adapter(StreamChunk(content='done'))
        assert await synthesize_wrap_up(adapter=mock, messages=messages) == 'done'
        summary = json.loads(mock.stream_chat.call_args.kwargs['messages'][1]['content'])
        assert not summary['tools'] and summary['historical_status'] == status
        assert before == messages
    finally:
        await p.model_gateway.close()
