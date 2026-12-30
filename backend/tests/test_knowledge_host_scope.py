"""Host scope stays authoritative across lookup, retry and candidate preparation."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemas.message import TextPart
from services.adapters.types import StreamChunk
from services.model_gateway_retry import ModelGatewayError
from services.handlers.chat.content_tools import discover
from services.handlers.chat.stream_setup import prepare_chat_stream
from services.knowledge_workspace.answer_plan import constrain_route_tools, invalidate_for_steer
from services.knowledge_workspace.candidates import CandidatePreparation
from services.tools import build_legacy_catalog
from services.tools.runtime_context import chat_context, prepare_initial_context
from tests.test_chat_gateway_retry_integration import A, environment, make_adapter


async def test_candidates_do_not_access_default_sources_before_admission():
    queries = []

    @contextmanager
    def cursor(**kwargs):
        def execute(sql, params):
            queries.append(sql)
            if 'public.messages' not in sql:
                raise AssertionError('access before model selection')
        yield SimpleNamespace(execute=execute, fetchone=lambda: {
            'content': [{'type':'text', 'text':'只使用附件，不读取知识库，销售分析'}]})

    anchor = SimpleNamespace(input_message_id='mid', conversation_id='cid', turn_id='tid')
    candidates = CandidatePreparation(SimpleNamespace(cursor=cursor), anchor)
    try:
        await candidates.task
        assert len(queries) == 1 and candidates.state == 'ready'
        assert candidates.terms and not candidates.bodies
    finally:
        await candidates.close()


async def test_closed_lookup_uses_same_scope_for_two_turns_and_reopens(environment, monkeypatch):
    from services.knowledge_workspace import answer_plan
    handler = environment.handler
    run = handler._knowledge_run = SimpleNamespace(introduction=lambda: {})
    monkeypatch.setattr(answer_plan, 'route_checkpoint_message',
                        lambda _, **kw: {'role':'system', 'content':answer_plan.CHECKPOINT_PREFIX})
    prepared = SimpleNamespace(knowledge_answer_plan={'reason':'hierarchical_route'}, messages=[])
    registry = build_legacy_catalog()
    def context():
        return chat_context(handler, user_id='user', conversation_id='conv', task_id='task', permission_mode='auto')
    initial = context()
    initial = replace(initial, feature_flags={**initial.feature_flags, 'knowledge_auto_discovery':True,
                                               'file_workspace_enabled':True})
    for _ in range(2):
        await constrain_route_tools(prepared, run, [])
        current = await prepare_initial_context(handler, initial, registry=registry)
        for scope in (current, context()):
            for query in ('knowledge_search','knowledge_workspace.read','knowledge_discover','知识快照'):
                assert not any(t['name'].startswith('knowledge_') for t in discover(scope, query))
        assert discover(current, 'file_search')
    invalidate_for_steer(prepared, run)
    reopened = await prepare_initial_context(handler, initial, registry=registry)
    assert discover(reopened, 'knowledge_workspace.read') and discover(reopened, 'knowledge_discover')


@pytest.mark.parametrize('change', ['close', 'revoke', 'missing'])
async def test_retry_rechecks_bound_knowledge(environment, change):
    first, second = make_adapter(), make_adapter(StreamChunk(content='ok'))
    environment.configure(first, second)
    handler = environment.handler
    p = await prepare_chat_stream(handler=handler, content=[TextPart(text='test')],
        user_id='user', conversation_id='conv', task_id='task', model_id=A,
        permission_mode='auto', needs_google_search=False, params={'_is_smart_mode':True}, context_anchor=object())
    from core.exceptions import AppException
    from services.knowledge_workspace.chat import KnowledgeRun

    cursor = Mock()
    cursor.fetchone.return_value = {"id": "selected"}
    cursor.fetchall.return_value = []
    @contextmanager
    def open_cursor():
        yield cursor

    repo = SimpleNamespace(cursor=open_cursor)
    selected = {"root": {"kind": "container", "id": "selected"}}
    run = handler._knowledge_run = KnowledgeRun(repo, "snapshot", {"refs": [selected], "items": []})
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
                                  'knowledge_refs_present':True, 'knowledge_auto_discovery':True,
                                  'file_workspace_enabled':True})
    async def fail(**kwargs):
        if change == 'close':
            run._retrieval_closed = True
        elif change == 'missing':
            cursor.fetchone.return_value = None
        else:
            run.revalidate = Mock(side_effect=PermissionError('revoked'))
        raise ConnectionError('offline')
        yield
    first.stream_chat.side_effect = fail
    names = ('knowledge_search', 'knowledge_discover', 'file_search')
    async def send():
        async for _ in p.model_gateway.stream_chat(messages=p.messages,
                tools=[build_legacy_catalog().require(n).to_schema() for n in names]):
            pass
    try:
        if change == 'close':
            await send()
            assert [t['function']['name'] for t in second.stream_chat.call_args.kwargs['tools']] == ['file_search']
        else:
            with pytest.raises(ModelGatewayError) as caught:
                await send()
            cause = caught.value.__cause__
            if change == 'missing':
                assert isinstance(cause, AppException) and cause.code == 'KNOWLEDGE_NOT_FOUND'
                assert cursor.execute.call_args.args[1][0] == 'selected'
            else:
                assert isinstance(cause, PermissionError) and str(cause) == 'revoked'
            second.stream_chat.assert_not_called()
        assert len(first.stream_chat.call_args.kwargs['tools']) == 3
    finally:
        await p.model_gateway.close()


@pytest.mark.parametrize('additional_delivery', [False, True])
async def test_knowledge_answer_and_export_do_not_share_whole_turn_stop(additional_delivery):
    import asyncio
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from tests.semantic_fixtures import semantic_request
    from tests.test_chat_execution_engine import _request
    from tests.test_knowledge_on_demand import prepared

    p, calls = prepared([('查询完毕', None)])
    p.knowledge_answer_plan = {'mode':'answer'}
    p.core_tools = ['file_search']
    p.execution_context = replace(p.execution_context, feature_flags={
        **p.execution_context.feature_flags, 'file_workspace_enabled':True})
    from tests.tool_runtime_support import IdentityDB
    handler = SimpleNamespace(org_id=None, db=IdentityDB('catalog', None),
                              _knowledge_run=SimpleNamespace(revalidate=Mock()))
    request = semantic_request(_request(), 'explain', continue_delivery=additional_delivery)
    await _run_loop(handler=handler, request=request, prepared=p, cancellation_event=asyncio.Event(),
                    sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[], runtime=None)
    assert len(calls) == 1
    if additional_delivery:
        assert 'file_search' in {t['function']['name'] for t in calls[0]['tools']}
    else:
        assert not calls[0]['tools'] and calls[0]['enable_builtin_tools'] is False


@pytest.mark.parametrize('evidence', ['used', 'packet', 'tool', 'refused', 'quoted'])
async def test_replay_requires_knowledge_only_for_consumed_sources(environment, monkeypatch, evidence):
    from core.exceptions import AppException
    from services.handlers.context_snapshot import ContextAnchor
    from services.knowledge_workspace.input_facts import KnowledgeInputFacts, CHECKPOINT_KEY
    from services.knowledge_workspace.answer_plan import PREFIX
    from services.handlers.resource_manifest import ResourceManifest

    monkeypatch.setattr('services.handlers.resource_manifest.build_resource_manifest',
                        lambda *a, **kw: ResourceManifest('task', 'mid', (), 'test'))
    handler = environment.handler
    handler._personal_context_allowed = False
    environment.configure(make_adapter())
    anchor = ContextAnchor('task', 'conv', 'turn', 'mid', 0, None, None)
    facts = KnowledgeInputFacts('conv', 'mid', None, 'question', ('text',), False)
    messages = [{'role':'user','content': PREFIX + 'knowledge_read'}]
    if evidence in ('tool', 'refused'):
        messages += [
            {'role':'assistant','tool_calls':[{'id':'read','function':{'name':'knowledge_read'}}]},
            {'role':'tool','tool_call_id':'read','content':[{'type':'text','text':
                '{"snapshot_id":"snapshot","items":[{"body":"secret"}]}' if evidence == 'tool'
                else '{"status":"not_started","error":"access_denied"}'}]}]
    if evidence == 'packet':
        messages.append({'role':'system','content':PREFIX+'{"items":[{"body":"secret"}]}'})
    replay = {CHECKPOINT_KEY:facts.checkpoint(knowledge_used=evidence=='used'), 'messages':messages}
    setup = prepare_chat_stream(handler=handler, content=[TextPart(text='test')], user_id='user',
        conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={}, context_anchor=anchor, replay_context=replay)
    if evidence in ('used', 'packet', 'tool'):
        with pytest.raises(AppException):
            await setup
        assert not environment.sessions
    else:
        p = await setup
        await p.model_gateway.close()
