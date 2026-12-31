"""Exercise the final provider payload as well as the pre-adapter history boundary."""
import json
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest

from schemas.message import TextPart
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.handlers.chat.catalog_browse import browse, category_of
from services.handlers.chat.catalog_usage import usage
from services.handlers.chat.content_tools import DISCOVER, DISCOVERY_SCHEMA
from services.handlers.chat.stream_setup import prepare_chat_stream
from services.model_gateway import _collect_stream_response
from services.model_tool_offer import consumed_functions
from services.task_execution.control_hints import project_control_hints
from services.task_execution.reference_boundary import ModelReferenceBoundary
from services.tools import ToolPolicy, build_legacy_catalog
from services.tools.model_contracts import offered_schema, project_model_tool
from tests.test_chat_gateway_retry_integration import environment  # noqa: F401
from tests.test_dashscope_responses import terminal
from tests.test_discovery_history_22 import read
from tests.test_host_guidance_offers import pair

SEARCH = 'web_search'
HOSTED = {'ok': True, 'tools': [], 'status': 'hosted'}
EXPIRED = {**HOSTED, 'status': 'historical'}


def lookup(args, page=HOSTED, name=DISCOVER):
    messages = pair(name, page)
    messages[0]['tool_calls'][0]['function']['arguments'] = args
    return messages


def replay(messages, hosted=(SEARCH,)):
    return project_control_hints(messages, [DISCOVERY_SCHEMA], candidate_allowed=lambda _: True,
                                 hosted=frozenset(hosted) if hosted is not None else None)


@pytest.mark.parametrize('args', [
    '{}', None, '[]', '{"query": " "}', '{"query": "other"}', '{"query": null}',
    '{"query":"other","query":"web_search"}', '{"query":"web_search","mode":"usage"}',
    '{"query":"web_search","action":NaN}', '{"query":"web_search"',
])
def test_hosted_requires_a_valid_original_lookup(args):
    assert read(replay(lookup(args))) == EXPIRED


def test_exact_hosted_lookup_is_scoped_to_one_batch_and_one_attempt():
    rows = lookup('{"query":" WEB_SEARCH "}')
    original = deepcopy(rows)
    assert replay(rows) == rows
    assert read(replay(rows, ())) == EXPIRED
    assert read(replay(rows, None)) == EXPIRED
    assert read(project_control_hints(rows, [])) == EXPIRED
    assert read(replay(rows + lookup('{}'))) == EXPIRED
    assert read(replay(lookup('{}') + rows)) == HOSTED
    assert rows == original
    ambiguous = deepcopy(rows)
    ambiguous[0]['tool_calls'] *= 2
    assert read(replay(ambiguous)) == EXPIRED
    unrelated = lookup('{}', name='other') + lookup('{}', {**HOSTED, 'status': 'no_match'})
    assert replay(unrelated, ()) == unrelated


def test_mixed_history_loses_only_stale_identity():
    rows = lookup('{"query":"search"}', {'ok': True, 'status': 'mixed', 'tools': [
        {'name': SEARCH, 'status': 'hosted'}, {'name': 'file_search', 'status': 'check_next_turn'}]})
    current = read(replay(rows, ()))
    assert current['status'] == 'check_next_turn'
    assert current['tools'] == [{'name': 'file_search', 'status': 'check_next_turn'}]


@pytest.mark.parametrize('model', ['qwen3.8-flash', 'kimi-k3'])
@pytest.mark.parametrize('initial, final', [(True, True), (False, False), (True, False),
                                             (False, True), (True, None)])
async def test_two_round_discovery_uses_current_wire_shape(environment, model, initial, final):
    packets = []

    def respond(request):
        packets.append(json.loads(request.content))
        if request.url.path.endswith('/responses'):
            event = terminal([{'type': 'message', 'content': [{'type': 'output_text', 'text': 'ok'}]}])
        else:
            event = {'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}
        return httpx.Response(200, text=f'data: {json.dumps(event)}\n\ndata: [DONE]\n\n')

    adapter = DashScopeChatAdapter('synthetic', model, builtin_tools_enabled=True)
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='https://mock.invalid')
    environment.configure(adapter)
    prepared = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text='test')],
        user_id='user', conversation_id='conv', task_id='task', model_id=model, permission_mode='auto',
        needs_google_search=False, params={'_is_smart_mode': True}, context_anchor=object())
    gateway = prepared.model_gateway
    context = prepared.execution_context
    registry = build_legacy_catalog()
    spec = registry.require(SEARCH)
    tools = [DISCOVERY_SCHEMA, project_model_tool(offered_schema(spec, context, ToolPolicy(registry)))]

    async def send(messages, enabled):
        wire, definitions = ModelReferenceBoundary(None).model_input(messages, deepcopy(tools))
        result = await _collect_stream_response(gateway, messages=wire, tools=definitions,
                                                enable_builtin_tools=enabled)
        return consumed_functions(result.attempt_context)

    try:
        rows = [{'role': 'user', 'content': 'test'}]
        first = await send(rows, initial)
        assert (SEARCH in first.hosted) is initial
        opts = dict(scope=(), registry=registry, offers=first.functions, hosted=first.hosted,
                    blocked=set(), restricted=False, pending_revision=False)
        args = {'mode': 'usage', 'tool': SEARCH}
        group = {'mode': 'browse', 'category': category_of(spec)}
        pages = [usage(context, args, **opts), browse(context, group, **opts),
                 HOSTED if initial else {'ok': True, 'tools': [first.functions[SEARCH]], 'status': 'ready'}]
        assert pages[0]['status'] == ('hosted' if initial else 'ready')
        assert any(t['name'] == SEARCH for t in pages[1]['tools'])
        for params, page in zip((args, group, {'query': SEARCH}), pages):
            rows.extend(lookup(json.dumps(params), page))
        original = deepcopy(rows)
        if final is None:
            prepared.execution_context = replace(context, authorized_tool_names=frozenset())
        last = await send(rows, final is not False)
        assert rows == original and len(packets) == 2
        assert (SEARCH in last.hosted) == (final is True)
        assert (SEARCH in last.functions) == (final is False)
        payload = packets[-1]
        actual = [json.loads(m['output']) for m in payload.get('input', []) if m.get('type') == 'function_call_output']
        actual += [json.loads(m['content']) for m in payload.get('messages', []) if m['role'] == 'tool']
        assert len(actual) == 3
        if final == initial:
            assert actual == pages
        else:
            assert all(page['status'] == 'historical' for page in actual)
            assert 'parameters' not in str(actual)
    finally:
        await gateway.close()


def test_duplicate_result_has_no_unique_pair_and_does_not_rewrite_ordinary_content():
    rows = lookup('{"query":"web_search"}')
    extra = dict(rows[-1], content='not a control')
    result = replay([*rows, deepcopy(rows[-1]), extra])
    assert read(result[:2]) == read(result[:3]) == EXPIRED
    assert result[-1] == extra


def test_existing_prerequisite_does_not_hide_other_valid_rows_in_same_category():
    from services.handlers.chat.stream_setup import _browse_visibility
    from services.tools.registry import ToolRegistry
    from tests.test_tool_policy import context

    catalog = build_legacy_catalog()
    pending = catalog.require('generate_image')
    search = replace(catalog.require(SEARCH), catalog_groups=(category_of(pending),))
    registry = ToolRegistry([pending, search])
    ctx = context()
    args = {'mode': 'browse', 'category': category_of(pending)}
    page = browse(ctx, args, scope=(), registry=registry, offers={}, hosted=set(),
                  blocked=set(), restricted=False, pending_revision=True)
    assert {x['name']: x['status'] for x in page['tools']} == {
        pending.name: 'prerequisite', SEARCH: 'available'}

    def visible(hosted, revoked=None):
        return _browse_visibility(ctx, registry, ToolPolicy(registry),
            lambda tool: tool['function']['name'] != revoked, None, hosted)(page, {})

    assert visible(frozenset())
    assert not visible(frozenset({SEARCH}))
    assert not visible(frozenset(), pending.name)


@pytest.mark.parametrize('second', ['usage', 'recovery', 'browse', 'hosted'])
def test_duplicate_discovery_results_are_all_filtered_on_revocation(second):
    def stale(mode):
        return {'ok': True, 'mode': mode, 'status': 'ready', 'parameters': {'private': True}}

    messages = lookup('{"query":"web_search"}', stale('usage'))
    messages.append(lookup('{}', HOSTED if second == 'hosted' else stale(second))[-1])
    outputs = replay(messages, ())
    assert all(json.loads(item['content'])['status'] == 'historical' for item in outputs[1:])
    assert 'private' not in str(outputs)


@pytest.mark.parametrize('reverse', [True, False])
def test_conflicting_external_call_cannot_confirm_hosted_or_rewrite_ordinary_data(reverse):
    rows = lookup('{"query":"web_search"}')
    calls = rows[0]['tool_calls']
    calls.extend(lookup('{}', name='external')[0]['tool_calls'])
    if reverse:
        calls.reverse()
    external = dict(rows[-1], content='{"mode":"usage","ok":true,"text":"authored"}')
    result = replay([*rows, external])
    assert read(result[:2]) == EXPIRED
    assert result[-1] == external


def test_ambiguous_recovery_cannot_use_otherwise_current_proof():
    rows = lookup('{}', {'ok': True, 'mode': 'recovery', 'status': 'ready'})
    result = project_control_hints([*rows, deepcopy(rows[1])], [DISCOVERY_SCHEMA],
        candidate_allowed=lambda _: True, usage_visible=lambda *args, **kw: True, hosted=frozenset())
    assert [json.loads(r['content'])['status'] for r in result[1:]] == ['historical', 'historical']
