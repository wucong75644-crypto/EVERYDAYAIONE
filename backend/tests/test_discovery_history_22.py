"""Discovery history informs the next attempt without recreating a grant."""
import copy
import json

import pytest

from services.handlers.chat.content_tools import DISCOVER, schema
from services.handlers.chat.tool_progress import discovery_result
from services.task_execution.control_hints import project_control_hints
from tests.test_host_guidance_offers import pair
from tests.test_chat_gateway_retry_integration import environment  # noqa: F401


def receipt():
    return {'ok': True, 'status': 'mixed', 'tools': [
        {'name': name, 'status': status, 'description': 'obsolete details'}
        for name, status in [('file_search', 'ready'), ('code_execute', 'check_next_turn'),
                             ('web_search', 'hosted'), ('generate_image', 'prerequisite')]]}


def offer(*names):
    return [schema(name, 'current', {}) for name in names]


def read(messages):
    return json.loads(messages[-1]['content'])


def test_mixed_history_projects_each_status_and_retains_the_source():
    raw = pair(DISCOVER, receipt())
    before = copy.deepcopy(raw)
    wire = project_control_hints(raw, offer(DISCOVER, 'file_search', 'code_execute'))
    projected = read(wire)
    assert projected['status'] == 'mixed'
    assert [(t['name'], t['status']) for t in projected['tools']] == [
        ('file_search', 'ready'), ('code_execute', 'check_next_turn'),
        ('web_search', 'hosted'), ('generate_image', 'prerequisite')]
    assert projected['tools'][1]['historical_status'] == 'check_next_turn'
    assert 'obsolete' not in str(projected)
    # The gateway can narrow the actual set between attempts.
    retry = project_control_hints(wire, offer(DISCOVER, 'file_search'), candidate_allowed=lambda n: False)
    assert read(retry) == {'ok': True, 'status': 'ready', 'tools': [{'name': 'file_search', 'status': 'ready'}]}
    assert raw == before


@pytest.mark.parametrize('status', ['ready', 'check_next_turn', 'hosted', 'prerequisite', 'mixed'])
def test_wrap_up_hides_revoked_item_details_without_counts(status):
    facts = receipt()
    if status != 'mixed':
        facts.update(status=status, tools=[row for row in facts['tools'] if row['status'] == status])
    rows = pair(DISCOVER, facts)
    unrelated = pair('external', facts)
    output = project_control_hints(rows + unrelated, [])
    assert output[2:] == unrelated
    assert read(output[:2]) == {'ok': True, 'status': 'historical', 'historical_status': status, 'tools': []}


def test_unloaded_history_keeps_identity_only_if_still_public():
    messages = pair(DISCOVER, receipt())
    visible = project_control_hints(messages, offer(DISCOVER), candidate_allowed=lambda n: n == 'code_execute')
    assert read(visible) == {'ok': True, 'status': 'check_next_turn',
                             'tools': [{'name': 'code_execute', 'status': 'check_next_turn'}]}
    assert not read(project_control_hints(visible, offer(DISCOVER), candidate_allowed=lambda _: False))['tools']


def test_progress_changes_when_an_item_becomes_available_and_preserves_order():
    first, second = receipt(), receipt()
    second['tools'][1]['status'] = 'ready'
    empty = {'ok': True, 'tools': [], 'status': 'no_match'}
    assert discovery_result([first, empty]) == ('candidates', [('mixed', first['tools']), ('no_match', [])])
    assert discovery_result([first]) != discovery_result([second])
    assert discovery_result([first, empty]) != discovery_result([empty, first])
    assert discovery_result([first, {'status': 'read_before_revision'}]) is None


async def test_mixed_gateway_retry_removes_revoked_tools_without_rewriting_checkpoint(environment, monkeypatch):
    from dataclasses import replace

    from schemas.message import TextPart
    from services.adapters.types import StreamChunk
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    from services.tools import build_legacy_catalog
    from tests.test_chat_gateway_retry_integration import make_adapter, A

    first, second = make_adapter(ConnectionError('offline')), make_adapter(StreamChunk(content='ok'))
    environment.configure(first, second)
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='check')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    gateway = prepared.model_gateway
    acquire = gateway._acquire_slot
    bounds = iter([None, frozenset()])

    async def wait(*args):
        lease = await acquire(*args)
        prepared.execution_context = replace(prepared.execution_context, authorized_tool_names=next(bounds))
        return lease

    monkeypatch.setattr(gateway, '_acquire_slot', wait)
    rows = pair(DISCOVER, receipt())
    source = copy.deepcopy(rows)
    tools = [*offer(DISCOVER), build_legacy_catalog().require('web_search').to_schema()]
    try:
        wire, visible = ModelReferenceBoundary(None).model_input(rows, tools)
        async for _ in gateway.stream_chat(messages=wire, tools=visible):
            pass
        active, removed = [read(adapter.stream_chat.call_args.kwargs['messages']) for adapter in (first, second)]
        assert any(item['name'] == 'web_search' and item['status'] == 'hosted' for item in active['tools'])
        assert removed['status'] == 'historical' and not removed['tools']
        assert 'obsolete' not in str(active)
        assert rows == source
    finally:
        await gateway.close()


def test_pending_history_cannot_promote_a_function_before_hosted_substitution():
    from services.adapters.dashscope.responses import response_input, response_tools
    facts = {'ok': True, 'status': 'check_next_turn',
             'tools': [{'name': 'web_search', 'status': 'check_next_turn'}]}
    tools = offer(DISCOVER, 'web_search')
    projected = project_control_hints(pair(DISCOVER, facts), tools)
    wire = response_input(projected, 'test')
    assert not any(tool.get('name') == 'web_search' for tool in response_tools(tools, ('web_search',)))
    assert json.loads(wire[-1]['output'])['tools'][0]['status'] == 'check_next_turn'


def test_revoked_revision_drops_recovery_references_on_retry():
    facts = {'status': 'revision_before_execution', 'ok': True, 'tools': [],
             'recovery': {'items': [{'id': 'obsolete'}]}}
    projected = project_control_hints(pair(DISCOVER, facts), offer(DISCOVER), candidate_allowed=lambda _: False)
    assert read(projected) == {'ok': True, 'status': 'historical', 'tools': []}
