"""Prepared declarations affect history only. Check the real provider boundary with synthetic HTTP."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.adapters.dashscope import chat_adapter
from services.model_dispatch import DispatchEvidence
from services.model_gateway import ModelGatewayError, _collect_stream_response, get_model_attempt_context
from services.model_tool_offer import consumed_functions, defer_tool_projection
from tests.test_attempt_tools import MESSAGES, dash
from tests.test_dashscope_responses import FUNCTION, SEARCH
from tests.test_model_gateway_retry import adapter, setup


def session_for(provider, project, **hooks):
    session, *_ = setup(provider, smart=False, models=('qwen3.8-flash', 'deepseek-v4-pro'))

    async def prepare(_, request):
        assert defer_tool_projection(project)
        await asyncio.sleep(0)
        return request

    session.request.retry_policy.prepare_stream = prepare
    session.request = replace(session.request, **hooks)
    return session


@pytest.mark.parametrize('hosted,thinking', [(True, 'enabled'), (True, 'disabled'), (False, 'enabled')])
async def test_projection_uses_one_conversion_after_host_and_before_budget(monkeypatch, hosted, thinking):
    wire, order = [], []
    provider = dash(wire, 'qwen3.8-flash')
    name = 'response_tools' if hosted else 'stable_tools'
    convert = Mock(wraps=getattr(chat_adapter, name))
    monkeypatch.setattr(chat_adapter, name, convert)

    def host(_, request):
        assert type(request) is dict and not defer_tool_projection(project)
        order.append('host')
        return dict(request, tools=[SEARCH], enable_builtin_tools=hosted)

    def project(messages, visible):
        order.append('project')
        assert get_model_attempt_context().tool_offer is None and not wire
        assert set(visible.functions) == (set() if hosted else {'web_search'})
        assert ('web_search' in visible.hosted) == hosted
        assert ('web_extractor' in visible.hosted) == (hosted and thinking == 'enabled')
        visible.functions.clear()  # projection cannot mutate the declaration
        return [*messages, {'role': 'user', 'content': 'projected'}]

    def budget(messages, tools, *_):
        assert messages[-1]['content'] == 'projected' and tools == [SEARCH]
        order.append('budget')

    async def before():
        assert not wire and get_model_attempt_context().tool_offer is None
        assert not defer_tool_projection(project)
        order.append('before')

    monkeypatch.setattr('services.skills.context_budget.assess_context', budget)
    session = session_for(provider, project, prepare_stream=host, before_provider=before)
    try:
        result = await _collect_stream_response(session, messages=MESSAGES, tools=[FUNCTION, SEARCH],
                                                skill_context=True, thinking_mode=thinking)
        assert order == ['host', 'project', 'budget', 'before']
        assert convert.call_count == 1 and len(wire) == 1
        assert 'projected' in str(wire[0].get('input', wire[0].get('messages')))
        assert result.attempt_context.tool_offer.tools == wire[0]['tools']
        assert ('web_search' in consumed_functions(result.attempt_context).functions) != hosted
        assert not defer_tool_projection(project)
    finally:
        await session.close()


@pytest.mark.parametrize('choice', ['none', 'required', 'auto', {'type':'function','function':{'name':'lookup'}}])
async def test_choice_has_identical_effect_in_projection_and_response(choice):
    wire, views = [], []
    session = session_for(dash(wire), lambda msgs, visible: views.append(visible) or msgs)
    try:
        result = await _collect_stream_response(session, messages=MESSAGES, tools=[SEARCH, FUNCTION],
                                                enable_builtin_tools=True, tool_choice=choice)
        assert views == [consumed_functions(result.attempt_context)]
        assert wire[0]['tool_choice'] == (choice if isinstance(choice, str) else {'type':'function','name':'lookup'})
    finally:
        await session.close()


@pytest.mark.parametrize('mutation', ['tools', 'tool_choice', 'model', 'forced_hosted', 'forced_removed', 'required_empty'])
async def test_mismatch_never_marks_dispatch(monkeypatch, mutation):
    wire = []
    proof = DispatchEvidence()
    session = session_for(dash(wire), lambda msgs, _: msgs, dispatch_evidence=proof)
    original = chat_adapter.stream_with_offer

    def change(*args, **kwargs):
        if mutation in ('tools', 'tool_choice', 'model'):
            kwargs['json'][mutation] = [] if mutation == 'tools' else 'none'
        return original(*args, **kwargs)

    monkeypatch.setattr(chat_adapter, 'stream_with_offer', change)
    options = {'tools': [FUNCTION, SEARCH], 'enable_builtin_tools': True}
    if mutation == 'required_empty':
        options.update(tools=[], tool_choice='required')
    if mutation.startswith('forced'):
        options['tool_choice'] = {'type': 'function', 'function': {'name': 'web_search'}}
        if mutation == 'forced_removed':
            options['tools'] = []
    try:
        with pytest.raises(ModelGatewayError):
            await _collect_stream_response(session, messages=MESSAGES, **options)
        assert not wire and proof.seal_if_unsent()
        assert session.last_attempt_context.tool_offer is None
    finally:
        await session.close()


async def test_declaration_alone_never_grants_consumption():
    d = dash([], 'qwen3.8-flash').tool_preparer({'tools': [SEARCH]}, None, None)
    assert consumed_functions(SimpleNamespace(tool_offer=d)).unavailable == 'TOOL_OFFER_UNVERIFIED'
    assert not defer_tool_projection(lambda *args: [])


async def test_retry_starts_from_original_input_and_drops_first_projection():
    first, second, declared = [], [], []
    session, *_ = setup(dash(first, 'qwen3.8-flash', status=429), dash(second, 'deepseek-v4-pro'),
                        models=('qwen3.8-flash', 'deepseek-v4-pro'))

    def project(msgs, view):
        declared.append(bool(view.hosted))
        assert msgs == MESSAGES
        return [*msgs, {'role': 'user', 'content': 'hosted-only' if view.hosted else 'local-only'}]

    def prepare(_, request):
        assert defer_tool_projection(project)
        return request

    session.request.retry_policy.prepare_stream = prepare
    try:
        result = await _collect_stream_response(session, messages=deepcopy(MESSAGES), tools=[SEARCH],
                                                enable_builtin_tools=True)
        assert declared == [True, False]
        assert len(first) == len(second) == 1
        assert 'hosted-only' in str(first) and 'hosted-only' not in str(second) and 'local-only' in str(second)
        assert set(consumed_functions(result.attempt_context).functions) == {'web_search'}
    finally:
        await session.close()


async def test_adapter_without_preparation_keeps_inline_projection():
    from services.adapters.types import StreamChunk
    opaque = adapter(StreamChunk(content='ok'))
    session, *_ = setup(opaque)

    def prepare(_, request):
        assert not defer_tool_projection(lambda *_: [])
        return dict(request, messages=[{'role':'user', 'content':'inline'}])

    session.request.retry_policy.prepare_stream = prepare
    try:
        await _collect_stream_response(session, messages=MESSAGES, tools=[FUNCTION])
        assert opaque.stream_chat.call_args.kwargs['messages'][0]['content'] == 'inline'
    finally:
        await session.close()


async def test_concurrent_projection_is_local_to_each_attempt():
    wire = []
    shared = dash(wire, 'qwen3.8-flash')
    sessions = []

    async def sample(hosted):
        def project(messages, visible):
            assert ('web_search' in visible.hosted) == hosted
            return [*messages, {'role': 'user', 'content': 'hosted-only' if hosted else 'local-only'}]

        session = session_for(shared, project)
        sessions.append(session)
        result = await _collect_stream_response(session, messages=MESSAGES, tools=[SEARCH],
                                                enable_builtin_tools=hosted)
        assert ('web_search' in consumed_functions(result.attempt_context).hosted) == hosted

    try:
        await asyncio.gather(sample(True), sample(False))
        assert len(wire) == 2
        assert {'hosted-only' in str(request) for request in wire} == {True, False}
        for request in wire:
            assert ('hosted-only' in str(request)) == ('input' in request)
            assert ('local-only' in str(request)) == ('messages' in request)
    finally:
        for session in sessions:
            await session.close()


@pytest.mark.parametrize('failure', ['budget', 'cancel', 'timeout'])
async def test_prepared_history_cannot_cross_failed_admission(monkeypatch, failure):
    from services.skills.context_budget import SkillContextBudgetError
    proof = DispatchEvidence()
    wire, views = [], []

    async def before():
        assert not wire and len(views) == 1
        if failure == 'cancel':
            raise asyncio.CancelledError
        raise asyncio.TimeoutError

    def budget(*_):
        if failure == 'budget':
            raise SkillContextBudgetError()

    monkeypatch.setattr('services.skills.context_budget.assess_context', budget)
    session = session_for(dash(wire), lambda msgs, visible: views.append(visible) or msgs,
                          dispatch_evidence=proof, before_provider=before)
    try:
        with pytest.raises(asyncio.CancelledError if failure == 'cancel' else ModelGatewayError):
            await _collect_stream_response(session, messages=MESSAGES, tools=[SEARCH], skill_context=True,
                                            enable_builtin_tools=True)
        assert not wire and proof.seal_if_unsent()
        assert session.last_attempt_context.tool_offer is None
        assert len(views) == 1 and 'web_search' in views[0].hosted
        assert not defer_tool_projection(lambda *_: [])
    finally:
        await session.close()
