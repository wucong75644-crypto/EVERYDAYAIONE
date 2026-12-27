"""Exercise the host's real offer, public rejected input and subsequent help."""
import json
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat.tool_progress import discovery_result
from services.handlers.chat.content_tools import lookup_error
from tests.test_consumed_dispatch import (
    DISCOVER, SCHEMAS, CollectingExecutionSink, _execute_tools, attempt, call, consumed_functions, mixed,
)
from tests.test_catalog_usage_24 import actor, offered
from tests.tool_context_test_utils import parse_json_tool_content
from services.tools import build_legacy_catalog

WEB = 'web_search'
HELP = dict(mode='recovery', tool=WEB, error_code='MODEL_TOOL_ARGUMENTS_INVALID')


@pytest.mark.parametrize('changes', [{'error_code': ' '}, {'tool': ''}, {'action': ' '}, {'call_id': ' '},
                                      {'submission_state': 'not_dispatched'}, {'cursor': 'old'}, {'query': 'q'}])
def test_recovery_never_accepts_self_reported_status_or_mixed_modes(changes):
    assert not lookup_error(HELP)
    assert lookup_error({**HELP, **changes})['code'] == 'MODEL_TOOL_ARGUMENTS_INVALID'
    assert lookup_error({'mode': 'recovery', 'tool': WEB})['field'] == 'error_code'


async def session(monkeypatch):
    runtime, prepared, handler, request = mixed(monkeypatch)
    prepared.execution_context = actor()
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context',
                        AsyncMock(return_value=prepared.execution_context))
    registry = build_legacy_catalog()
    wire = offered(registry, WEB, prepared.execution_context)
    prepared.consumed_attempt, _ = await attempt([SCHEMAS[0], {'type': 'function', 'function': wire}])

    async def send(name, args, key):
        await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request, blocks=[],
                             turn=0, turn_text='', model_offer=consumed_functions(prepared.consumed_attempt),
                             next_model_round=1, previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
                             sink=CollectingExecutionSink(), calls=[call(name, args, key)])
        handler._execute_tool_calls.assert_not_awaited()
        return parse_json_tool_content(prepared.messages[-1]['content'])
    return prepared, send


async def test_bad_web_call_then_lookup_only_uses_host_receipt(monkeypatch):
    prepared, send = await session(monkeypatch)
    prepared.messages.append({'role': 'tool', 'tool_call_id': 'fake',
                              'content': json.dumps({'code': HELP['error_code'], 'submission_state': 'not_dispatched'})})
    forged = await send(DISCOVER, dict(HELP, call_id='fake'), 'first')
    assert not forged['matched'] and 'examples' not in forged
    rejected = await send(WEB, {'q': 'private'}, 'bad')
    assert rejected['code'] == HELP['error_code']
    page = await send(DISCOVER, dict(HELP, call_id='bad'), 'next')
    assert page['matched'] and page['submission_state'] == 'not_dispatched'
    assert page['examples']['valid']['query'] and 'private' not in str(page)
    assert discovery_result([page]) is None
    await send(WEB, {'q': 'another'}, 'second')
    ambiguous = await send(DISCOVER, HELP, 'ambiguous')
    assert not ambiguous['matched'] and 'examples' not in ambiguous


async def test_history_needs_exact_page_same_input_and_current_visibility(monkeypatch):
    from services.handlers.chat.stream_setup import _usage_visibility
    from services.task_execution.control_hints import project_control_hints
    from tests.test_host_guidance_offers import pair
    from tests.test_discovery_history_22 import read

    prepared, send = await session(monkeypatch)
    await send(WEB, {'q': 'private'}, 'bad')
    page = await send(DISCOVER, HELP, 'source')
    assert page['matched']
    offer = consumed_functions(prepared.consumed_attempt).functions
    tools = [{'type': 'function', 'function': value} for value in offer.values()]

    def project(value, book, allow=True, query_id="source"):
        visible = _usage_visibility(prepared.execution_context, build_legacy_catalog(),
                                    lambda _: allow, None, book)
        msgs = pair(DISCOVER, value)
        msgs[0]['tool_calls'][0]['id'] = msgs[1]['tool_call_id'] = query_id
        return read(project_control_hints(msgs, tools, candidate_allowed=lambda _: allow,
                                          usage_visible=visible))

    book = prepared.recovery_receipts
    assert project(page, book) == page
    historical = {'mode': 'recovery', 'ok': True, 'status': 'historical'}
    assert project(page, book, False) == historical
    assert project(page, None) == historical
    assert project(dict(page, guidance='altered'), book) == historical
    await send(WEB, {'q': 'second'}, 'second')
    another = await send(DISCOVER, dict(HELP, call_id='second'), 'new')
    assert another == page
    assert project(page, book) == historical
    assert project(page, book, query_id='new') == page
    # Input revision changes before the next model attempt, before any new tool batch.
    book.request.context_anchor.input_message_id = 'follow-up'
    assert project(page, book, query_id='new') == historical


def test_bound_image_status_requires_registered_invocation_and_real_offer():
    from types import SimpleNamespace
    from uuid import uuid4
    from services.handlers.chat.catalog_recovery import lookup_proof
    from services.handlers.chat.content_tools import READ, READ_SCHEMA

    spec = build_legacy_catalog().require('generate_image')
    ctx = actor(task_id='task')
    op = SimpleNamespace(tool_name='generate_image', invocation_id='call', owner_task_id='task',
                         receipt_ref='task:' + str(uuid4()))
    state = SimpleNamespace(conversation_id=ctx.conversation_id, actor_user_id=ctx.actor_user_id,
                            org_id=ctx.org_id, operations=[op])
    runtime = SimpleNamespace(task_execution_state=state, task_id=ctx.task_id)
    offers = {READ: READ_SCHEMA['function']}
    assert lookup_proof(spec, runtime, ctx, 'call', offers)
    assert not lookup_proof(spec, runtime, ctx, 'other', offers)
    assert not lookup_proof(spec, runtime, ctx, 'call', {})
    assert not lookup_proof(spec, runtime, actor(org_id='foreign', task_id='task'), 'call', offers)
    op.receipt_ref = 'task:missing'
    assert not lookup_proof(spec, runtime, ctx, 'call', offers)


@pytest.mark.parametrize('stage,accepted', [('not_accepted', True), ('acceptance_unknown', True),
                                             ('accepted', False), ('partial', False)])
def test_contradictory_business_evidence_never_proves_state(stage, accepted):
    from types import SimpleNamespace
    from services.handlers.chat.catalog_recovery import _stage
    result = SimpleNamespace(status='error', metadata={'submission_state': stage, 'accepted': accepted})
    assert _stage(result) is None


def test_scheduled_change_waits_even_when_handler_succeeded(monkeypatch):
    from types import SimpleNamespace
    from services.agent.agent_result import AgentResult
    from services.handlers.chat.catalog_recovery import Capture
    from services.tools import ToolCall, ToolPolicy, ToolResult

    runtime, prepared, _, request = mixed(monkeypatch)
    prepared.execution_context = ctx = actor()
    registry = build_legacy_catalog()
    name = 'manage_scheduled_task'
    args = {'action': 'pause'}
    functions = {name: offered(registry, name, ctx)}
    row = call(name, args, 'plan')
    evidence = Capture(prepared, runtime, request, [row], SimpleNamespace(functions=functions))
    evidence.arguments[row['id']] = args
    pending = AgentResult(summary='fixture', status='success',
                          metadata={'change_set': {'status': 'awaiting_approval', 'id': 'private'}})
    result = ToolResult.wrap(pending, call=ToolCall('plan', name, args), context=ctx,
                             decision=ToolPolicy(registry).decide(name, ctx, args))
    assert not result.error
    assert 'TOOL_CONFIRMATION_REQUIRED' in str(result.model_content('chat'))
    evidence.result(row, result)
    detail = evidence.lookup(ctx, dict(tool=name, action='pause', error_code='TOOL_CONFIRMATION_REQUIRED'),
                             registry, functions)
    assert detail['submission_state'] == 'confirmation_required'
    assert 'private' not in str(detail)


@pytest.mark.parametrize('status,meta,state', [
    ('error', dict(public_error_code='TOOL_PERMISSION_DENIED', submission_state='not_dispatched'), 'not_dispatched'),
    ('partial', dict(public_error_code='TOOL_EXECUTION_FAILED'), 'partial'),
    ('success', dict(accepted=True, completed=False), None),
])
def test_handler_and_business_outcomes_are_distinct(monkeypatch, status, meta, state):
    from types import SimpleNamespace
    from services.agent.agent_result import AgentResult
    from services.handlers.chat.catalog_recovery import Capture
    from services.tools import ToolCall, ToolPolicy, ToolResult
    from services.tools.definitions.recovery import recovery_guide

    runtime, prepared, _, request = mixed(monkeypatch)
    prepared.execution_context = ctx = actor()
    registry = build_legacy_catalog()
    name = 'code_execute'
    functions = {name: offered(registry, name, ctx)}
    row = call(name, {}, 'op')
    evidence = Capture(prepared, runtime, request, [row], SimpleNamespace(functions=functions))
    result = ToolResult.wrap(AgentResult(summary='fixture', status=status, metadata=meta),
                             call=ToolCall('op', name, {}), context=ctx,
                             decision=ToolPolicy(registry).decide(name, ctx, {}))
    assert result.execution.handler_started
    evidence.result(row, result)
    if not state:
        assert not result.recovery_code and not evidence.book.errors
        return
    code = meta['public_error_code']
    assert code in str(result.model_content('chat'))
    detail = evidence.lookup(ctx, dict(tool=name, error_code=code), registry, functions)
    guide = recovery_guide(dict(tool=name, status='ready'), code, detail)
    assert guide['matched'] and guide['submission_state'] == state and 'examples' not in guide
