"""Usage is a read-only control, including when replayed before another attempt."""
from copy import deepcopy
from dataclasses import replace

import pytest

from services.handlers.chat import content_tools
from services.handlers.chat.tool_progress import discovery_result
from services.task_execution.control_hints import project_control_hints
from tests.test_catalog_lookup_23 import lookup
from tests.test_chat_gateway_retry_integration import environment, make_adapter, A
from tests.test_discovery_history_22 import read
from tests.test_host_guidance_offers import pair


USAGE = {'mode': 'usage', 'tool': 'file_search'}
HISTORY = {'ok': True, 'mode': 'usage', 'status': 'historical'}


@pytest.mark.parametrize('args, field', [
    ({'mode': 'usage'}, 'tool'),
    ({'mode': 'usage', 'tool': ' '}, 'tool'),
    ({'tool': 'file_search'}, 'mode'),
    ({**USAGE, 'category': 'files'}, 'category'),
    ({**USAGE, 'cursor': 'page'}, 'cursor'),
    ({**USAGE, 'query': 'file_search'}, 'query'),
    ({**USAGE, 'action': ''}, 'action'),
    ({'mode': 'browse', 'tool': 'web_search'}, 'tool'),
    ({'mode': 'browse', 'action': 'list'}, 'action'),
    ({'query': 'file_search', 'tool': 'file_search'}, 'tool'),
])
async def test_modes_do_not_fall_back(monkeypatch, args, field):
    result = await lookup(monkeypatch, args)
    assert result['code'] == 'MODEL_TOOL_ARGUMENTS_INVALID'
    assert result['submission_state'] == 'not_dispatched'
    assert result.get('field') == field or any(item['path'] == '$.' + field for item in result.get('issues', []))


async def test_usage_with_real_offer_never_registers_candidates(monkeypatch):
    page = await lookup(monkeypatch, USAGE, {'names': ['code_execute']})
    assert page['mode'] == 'usage' and page['status'] == 'ready'
    assert 'keyword' in page['parameters']['properties']
    assert discovery_result([page]) is None
    assert discovery_result([{'status': 'ready', 'tools': [{}]}, page]) is None
    unoffered = await lookup(monkeypatch, {**USAGE, 'tool': 'web_search'})
    assert unoffered['status'] == 'available'
    assert await lookup(monkeypatch, {**USAGE, 'tool': 'nonexistent'}) == {
        'ok': False, 'mode': 'usage', 'error': 'unavailable'}


def test_usage_receipts_only_apply_to_bound_control():
    facts = {'ok': True, 'mode': 'usage', 'status': 'ready', 'parameters': {'private': True}}
    raw = pair(content_tools.DISCOVER, facts) + pair('other', facts)
    original = deepcopy(raw)
    projected = project_control_hints(raw, [])
    assert read(projected[:2]) == HISTORY
    assert read(projected) == facts and raw == original


async def test_retry_rechecks_usage_version_and_authority(environment):
    from schemas.message import TextPart
    from services.handlers.chat.catalog_usage import usage
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from services.task_execution.reference_boundary import ModelReferenceBoundary
    from services.tools import build_legacy_catalog

    environment.configure(make_adapter())
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='check')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    gateway = prepared.model_gateway
    try:
        facts = usage(prepared.execution_context, {'mode': 'usage', 'tool': 'web_search'},
                      scope=(), registry=build_legacy_catalog(), offers={}, hosted=set(), blocked=set(),
                      restricted=False, pending_revision=False)
        assert facts['ok'] and facts['status'] == 'available'
        source = pair(content_tools.DISCOVER, facts) + pair(content_tools.DISCOVER, dict(facts, version='old'))
        original = deepcopy(source)
        wire, tools = ModelReferenceBoundary(None).model_input(source, [content_tools.DISCOVERY_SCHEMA])
        prepare = gateway.request.retry_policy.prepare_stream
        active = await prepare(gateway, {'tools': tools, 'messages': wire})
        assert read(active['messages'][:2]) == facts
        assert read(active['messages']) == HISTORY
        prepared.execution_context = replace(prepared.execution_context, authorized_tool_names=frozenset())
        revoked = await prepare(gateway, {'tools': tools, 'messages': wire})
        assert read(revoked['messages'][:2]) == HISTORY and source == original
    finally:
        await gateway.close()


def test_usage_lookup_lazy_and_memoized_only_per_attempt(monkeypatch):
    from unittest.mock import Mock
    from services.handlers.chat.stream_setup import _usage_visibility
    from tests.test_tool_policy import context

    facts = {'ok': True, **USAGE, 'version': 'one', 'status': 'available'}
    reader = Mock(return_value=facts)
    permitted = Mock(return_value=True)
    registry = object()
    monkeypatch.setitem(content_tools.CATALOG_READERS, 'usage', reader)
    tools = [content_tools.DISCOVERY_SCHEMA]
    visible = _usage_visibility(context(), registry, permitted, None)
    options = dict(candidate_allowed=lambda _: True, usage_visible=visible)
    ordinary = pair(content_tools.DISCOVER, {'ok': True, 'status': 'no_match', 'tools': []})
    assert project_control_hints(ordinary, tools, **options) == ordinary
    reader.assert_not_called()
    pages = pair(content_tools.DISCOVER, facts) * 12
    assert project_control_hints(pages, tools, **options) == pages
    reader.assert_called_once()
    assert reader.call_args.kwargs['registry'] is registry
    permitted.assert_called_once()
    permitted.reset_mock(return_value=True)
    permitted.return_value = False
    options['usage_visible'] = _usage_visibility(context(), registry, permitted, None)
    assert read(project_control_hints(pages, tools, **options)) == HISTORY
    reader.assert_called_once()
    permitted.assert_called_once()


def test_verified_examples_disappear_after_action_revocation():
    import json
    from services.handlers.chat.stream_setup import _usage_visibility
    from services.tools import build_legacy_catalog
    from tests.test_catalog_usage_24 import actor, offered, lookup as guide

    registry = build_legacy_catalog()
    name = 'manage_scheduled_task'
    offer = {name: offered(registry, name, actor())}
    page = json.loads(json.dumps(guide(registry, name, 'delete')))
    assert page['examples']['valid']['action'] == 'delete'
    assert _usage_visibility(actor(), registry, lambda _: True, None)(page, offer)
    narrowed = actor(action_limit='read')
    assert not _usage_visibility(narrowed, registry, lambda _: True, None)(page, offer)
