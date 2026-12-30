"""Managed reads are sampled for one model turn and cannot grow on retries."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import get_settings
from services.handlers.chat import stream_setup, turn_catalog
from services.handlers.chat.tool_loop import visible_schemas
from services.model_gateway import ModelGateway, ModelRetryPolicy
from tests.test_mcp_request_catalog import entry
from tests.tool_runtime_support import IdentityDB


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_connectors_enabled", True)
    reader = Mock(return_value=(entry("first"),))
    monkeypatch.setattr("services.tools.mcp_grants.managed_tools", reader)
    return reader


async def prepare(monkeypatch):
    adapter = SimpleNamespace(stream_chat=Mock(), close=AsyncMock(), supports_google_search=False)
    gateway = ModelGateway(adapter_factory=Mock(return_value=adapter))
    monkeypatch.setattr("services.model_gateway.get_model_gateway", lambda: gateway)
    monkeypatch.setattr(stream_setup, "_prepare_request_context", lambda *_: SimpleNamespace())
    handler = SimpleNamespace(org_id="org", db=IdentityDB("actor", "org"),
        _extract_text_content=lambda _: "问题", _build_llm_messages=AsyncMock(return_value=[]),
        _build_model_retry_policy=lambda **kw: ModelRetryPolicy(
            build_context=Mock(return_value=None), route=AsyncMock(), record_breaker=Mock()))
    prepared = await stream_setup.prepare_chat_stream(
        handler=handler, content=[], user_id="actor", conversation_id="conv", task_id="task",
        model_id="model-1", model_request_id="request", permission_mode="auto",
        needs_google_search=False, params={}, context_anchor=None)
    prepared.turn_catalog = prepared.sampled_catalog = await turn_catalog.sample(handler, prepared)
    return prepared


@pytest.mark.asyncio
async def test_attempt_ceiling_withdrawal_and_provider_retry(monkeypatch, managed):
    prepared = await prepare(monkeypatch)
    initial = prepared.turn_catalog
    name = managed.return_value[0][0].name
    ctx = prepared.execution_context
    def visible(scope):
        return {s["function"]["name"]:s for s in visible_schemas(initial, scope, prepared.permission, "org", [], set())}
    assert name not in visible(replace(ctx, authorized_tool_names=frozenset()))
    kwargs = {"tools": [visible(ctx)[name]], "tool_choice": {"type":"function","function":{"name":name}}}
    attempt = prepared.model_gateway.request.retry_policy.prepare_stream
    session = prepared.model_gateway
    assert (await attempt(session, {"tools": [], "enable_builtin_tools": False}))["tools"] == []
    assert (await attempt(session, kwargs))["tools"] == kwargs["tools"]
    managed.return_value = (entry("first", 2), entry("new"))
    retry = await attempt(session, kwargs)
    assert retry["tools"] == [] and retry["tool_choice"] is None
    managed.return_value = (entry("first"),)
    assert (await attempt(session, kwargs))["tools"] == []
    assert prepared.sampled_catalog.get(name) is None
    await session.close()


@pytest.mark.asyncio
async def test_restore_requires_exact_original_proof_and_live_access(managed):
    from tests.test_tool_execution import context
    prepared = SimpleNamespace(execution_context=context(feature_flags={"mcp_connectors_enabled":True}))
    handler = SimpleNamespace(db=object())
    runtime = SimpleNamespace(task_id="t", turn_id="round", conversation_id="chat", checkpoint_base={})
    initial = await turn_catalog.sample(handler, prepared)
    name = managed.return_value[0][0].name
    calls = [{"name":name, "id":"c", "arguments":"{}"}]
    async def recovered():
        return (await turn_catalog.restore(handler, prepared, runtime, calls)).get(name)
    assert await recovered() is None
    turn_catalog.remember(runtime, calls, initial, SimpleNamespace(functions={name:{}}))
    assert await recovered() == initial.require(name)
    binding, tool = managed.return_value[0]
    for change in (dict(instance_id="changed"), dict(profile_version="changed"), dict(credential_version=9)):
        managed.return_value = ((replace(binding, **change), tool),)
        assert await recovered() is None
    managed.return_value = ((binding, tool), entry("unrelated"))
    assert await recovered() == initial.require(name)
    from services.task_execution.reducer import digest
    runtime.checkpoint_base[turn_catalog._PROOFS]["c"] = digest([
        "t", "round", "chat", "c", name, "{}", binding.user_id, binding.org_id, binding.digest])
    assert await recovered() is None
    turn_catalog.remember(runtime, calls, initial, SimpleNamespace(functions={name:{}}))
    calls[0]["id"] = "other"
    assert await recovered() is None
    calls[0]["id"] = "c"
    managed.return_value = (entry("first", 2),)
    assert await recovered() is None
    prepared.skill_catalog = initial
    assert (await turn_catalog.sample(handler, prepared)).get(name) is None
    managed.return_value = ()
    assert await recovered() is None


@pytest.mark.parametrize("mode", ["usage", "query", "dispatch"])
@pytest.mark.parametrize("revoked", [False, True])
async def test_consumed_managed_definition(monkeypatch, managed, mode, revoked):
    import json
    from tests.test_consumed_dispatch import (
        DISCOVER, SCHEMAS, CollectingExecutionSink, _execute_tools, attempt, call, consumed_functions, mixed,
    )
    from tests.test_tool_execution import context
    runtime, p, handler, request = mixed(monkeypatch)
    handler.db = object()
    p.execution_context = context(feature_flags={"mcp_connectors_enabled":True})
    monkeypatch.setattr("services.handlers.chat.execution_engine.current_tool_context",
                        AsyncMock(return_value=p.execution_context))
    registry = p.sampled_catalog = await turn_catalog.sample(handler, p)
    name = managed.return_value[0][0].name
    p.consumed_attempt, _ = await attempt([SCHEMAS[0], registry.require(name).to_schema()])
    if revoked:
        managed.return_value = ()
    args = {"mode":"usage","tool":name} if mode == "usage" else {"query":name}
    proposed = call(name, {}, "read") if mode == "dispatch" else call(DISCOVER, args, "lookup")
    await _execute_tools(runtime=runtime, prepared=p, handler=handler, request=request, blocks=[],
        turn=0, turn_text="", model_offer=consumed_functions(p.consumed_attempt), next_model_round=1,
        previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
        sink=CollectingExecutionSink(), calls=[proposed])
    if mode == "dispatch":
        # Execution's live access gate runs inside the real tool runtime.
        assert handler._execute_tool_calls.await_args.kwargs["sampled_catalog"] is registry
    else:
        handler._execute_tool_calls.assert_not_awaited()
        result = json.loads(p.messages[-1]["content"])
        assert (result.get("status") == "ready") is not revoked
        if revoked:
            assert "Public lookup" not in str(result)


@pytest.mark.parametrize("variant", [None, "existing_source", "task"])
async def test_image_attempt_refresh(monkeypatch, variant):
    from services.task_execution.direct_loop import existing_image_source_schema
    from services.task_execution.dispatch import annotate_task_tools
    from services.tools.model_contracts import offered_argument_error
    from services.handlers.chat.catalog_usage import usage
    settings = get_settings()
    for k,v in dict(chat_image_async_enabled=True, chat_image_transparent_enabled=True,
                    chat_image_max_credits=917, ecom_image_planning_enabled=True).items():
        monkeypatch.setattr(settings,k,v)
    p = await prepare(monkeypatch)
    p.image_offer_variant = variant
    session = p.model_gateway
    attempt = session.request.retry_policy.prepare_stream
    initial = p.turn_catalog
    image = initial.require('generate_image').to_schema()
    planner = initial.require('plan_ecommerce_images').to_schema()
    if variant == 'existing_source':
        image = existing_image_source_schema(image)
    if variant == 'task':
        image = annotate_task_tools([image], initial)[0]
    fn = image['function']
    fn['parameters']['properties'].pop('resolution')
    choice = dict(type='function',function=dict(name='generate_image'))
    kwargs = dict(tools=[image,planner],tool_choice=choice)
    # A stale declaration must disappear on an unbound chat retry.
    assert (await attempt(session, kwargs))['tools'] == [image]
    settings.chat_image_max_credits = 213
    settings.chat_image_transparent_enabled = False
    retry = await attempt(session,kwargs)
    new = retry['tools'][0]['function']
    assert '213积分' in new['description'] and '917积分' not in new['description']
    assert 'transparent' not in str(new)
    assert ('capability' in new['description']) == (variant == 'task')
    assert new['parameters']['oneOf'] == fn['parameters']['oneOf']
    assert 'background' in fn['parameters']['properties']
    assert set(new['parameters']['properties']) == set(fn['parameters']['properties']) - {'background'}
    assert offered_argument_error('generate_image',dict(mode='text_to_image',prompt='abc',background='transparent'),
                                  new['parameters'],public=True)
    page = usage(p.execution_context, {'tool':'generate_image'}, scope=(), registry=p.sampled_catalog,
                 offers={'generate_image':new}, hosted=set(), blocked=set(), restricted=False, pending_revision=False)
    assert page['parameters'] == new['parameters']
    settings.chat_image_transparent_enabled = True
    assert 'transparent' not in str((await attempt(session,kwargs))['tools'][0])
    monkeypatch.setattr(settings,'chat_image_allowed_user_ids','another')
    disabled = await attempt(session,kwargs)
    assert not disabled['tools'] and disabled['tool_choice'] is None
    await session.close()


@pytest.mark.parametrize('mode',['usage','recovery','browse','query'])
def test_discovery_never_enters_detached_summary(mode):
    from services.handlers.chat.content_tools import DISCOVER
    from services.handlers.context_compressor.summary import _build_loop_summary_input
    messages = [dict(role='assistant', tool_calls=[dict(id='lookup',function=dict(name=DISCOVER))]),
                dict(role='tool', tool_call_id='lookup', content='revoked_' + mode),
                dict(role='tool', tool_call_id='local', content='ordinary')]
    summary = _build_loop_summary_input(messages,[0,1,2])
    assert 'ordinary' in summary and 'revoked_' not in summary


async def test_turn_image_denial_does_not_reach_handler(monkeypatch):
    from tests.tool_runtime_support import MockHandlerExecutor
    settings = get_settings()
    monkeypatch.setattr(settings, 'chat_image_async_enabled', True)
    monkeypatch.setattr(settings, 'ecom_image_planning_enabled', True)
    exe = MockHandlerExecutor(agent_domain='general', tool_entrypoint='model')
    owner = exe.tool_runtime
    assert owner.context().feature_flags['chat_image_async_enabled']
    settings.chat_image_async_enabled = False
    for name in ('generate_image', 'plan_ecommerce_images'):
        result = await owner.execute(name, {}, call_id=name)
        assert result.status == 'denied' and result.execution.status == 'not_started'
        assert result.decision.reason == 'feature_unavailable:chat_image_async_enabled'
    exe.handler.assert_not_awaited()
