"""Catalog receipts must not promote tools or expose a revoked page on retry."""
import copy
from dataclasses import replace

import pytest

from services.handlers.chat.content_tools import DISCOVER
from services.handlers.chat.tool_progress import discovery_result
from services.task_execution.control_hints import project_control_hints
from tests.test_chat_gateway_retry_integration import environment, make_adapter, A
from tests.test_discovery_history_22 import offer, read
from tests.test_host_guidance_offers import pair


def page(items):
    return {'ok': True, 'mode': 'browse', **items, 'next_cursor': 'page-2'}


def test_browse_is_not_a_repeated_candidate_or_search_miss():
    first = page({'categories': ['web']})
    last = {'ok': True, 'mode': 'browse', 'tools': []}
    assert discovery_result([first, first, last]) is None
    assert discovery_result([last, {'status': 'no_match', 'tools': []}]) is None


@pytest.mark.parametrize('items', [{'categories': ['private']},
                                    {'tools': [{'name': 'private', 'status': 'available'}]}])
def test_synthesis_without_discovery_hides_pages_only_for_host_receipts(items):
    facts = page(items)
    raw = pair(DISCOVER, facts) + pair('other', facts)
    original = copy.deepcopy(raw)
    projected = project_control_hints(raw, [])
    assert read(projected[:2]) == {'ok': True, 'mode': 'browse', 'status': 'historical'}
    assert read(projected) == facts and raw == original


@pytest.mark.parametrize('categories', [True, False])
async def test_retry_rechecks_browse_without_rewriting_previous_results(environment, categories):
    from schemas.message import TextPart
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    from services.tools import build_legacy_catalog

    environment.configure(make_adapter())
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='check')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    gateway = prepared.model_gateway
    spec = build_legacy_catalog().require('web_search')
    summary = spec.to_schema()['function']['description'].splitlines()[0][:240]
    facts = page({'categories': [spec.catalog_groups[0]]} if categories else {
        'tools': [{'name': spec.name, 'status': 'available', 'description': summary}]})
    source = pair(DISCOVER, facts)
    ref = copy.deepcopy(source)
    wire, tools = ModelReferenceBoundary(None).model_input(source, offer(DISCOVER))
    prepare = gateway.request.retry_policy.prepare_stream
    try:
        active = await prepare(gateway, {'tools': tools, 'messages': wire})
        assert read(active['messages']) == facts
        assert active['tools'] == tools
        prepared.execution_context = replace(prepared.execution_context, authorized_tool_names=frozenset())
        revoked = await prepare(gateway, {'tools': tools, 'messages': wire})
        assert read(revoked['messages']) == {'ok': True, 'mode': 'browse', 'status': 'historical'}
        assert source == ref
    finally:
        await gateway.close()


def test_recheck_is_lazy_and_old_action_summary_is_not_republished():
    from unittest.mock import Mock
    from services.handlers.chat.stream_setup import _browse_visibility
    from services.tools import ToolPolicy
    from tests.test_tool_policy import context
    from services.tools import build_legacy_catalog

    registry = build_legacy_catalog()
    allowed = Mock(return_value=True)
    visible = _browse_visibility(context(action_limit='read'), registry, ToolPolicy(registry), allowed, None)
    tools = offer(DISCOVER)
    regular = pair(DISCOVER, {'ok': True, 'status': 'no_match', 'tools': []})
    options = dict(candidate_allowed=lambda _: True, browse_visible=visible)
    assert project_control_hints(regular, tools, **options) == regular
    allowed.assert_not_called()
    stale = pair(DISCOVER, page({'tools': [{'name': 'manage_scheduled_task',
        'description': '创建、删除定时任务', 'status': 'available'}]}))
    retry = project_control_hints(stale + stale, tools, **options)
    assert read(retry) == {'ok': True, 'mode': 'browse', 'status': 'historical'}
    allowed.assert_called_once()
