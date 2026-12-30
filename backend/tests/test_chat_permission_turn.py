import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import get_settings
from services.handlers.chat import content_tools, stream_setup
from services.handlers.chat.tool_loop import current_tool_context
from services.tools import build_legacy_catalog, ToolPolicy
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat.public_output import CONTRACT, OPEN
from services.tools import runtime_context as facts
from tests.test_content_objects import run_content_loop
from tests.test_model_directed_loop import call, case, execute
from tests.test_skill_chat_creation import admin_db

EDIT = {'list_personal_skills_for_edit', 'get_personal_skill_for_edit', 'prepare_skill_draft'}


def setup(monkeypatch, states):
    r, p, h, q = case()
    p.execution_context = replace(p.execution_context, feature_flags={
        **p.execution_context.feature_flags, 'skill_catalog_enabled': True,
        'skill_chat_creation_enabled': True, 'file_workspace_enabled': True})
    identity = Mock(side_effect=states)
    monkeypatch.setattr(facts, '_check_identity', identity)
    return r, p, h, q, identity


@pytest.mark.parametrize('states,platform,counts,files,replay', [
    ([True, False, True], True, [3, 0, 3], [True]*3, False),
    ([False, True, True], True, [0, 3, 3], [True]*3, False),
    ([True]*3, False, [0]*3, [True]*3, False),
    ([RuntimeError(), True, True], True, [0, 3, 3], [False, True, True], False),
    ([False, True, False], True, [0, 3, 0], [True]*3, True),
])
async def test_turns(monkeypatch, states, platform, counts, files, replay):
    r, base, h, q = case()
    settings = get_settings()
    for flag in ('skill_catalog_enabled', 'file_workspace_enabled'):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, 'skill_chat_creation_enabled', platform)
    h.db = admin_db()
    h.db.rows['conversations']['user_id'] = q.user_id
    h._extract_text_content = lambda _: '查询资料'
    h._extract_workspace_files = lambda _: []
    h._build_llm_messages = AsyncMock(return_value=base.messages)
    h._build_model_retry_policy = lambda **kw: SimpleNamespace()
    gateway = SimpleNamespace(adapter_name='isolated', close=AsyncMock())
    monkeypatch.setattr('services.model_gateway.get_model_gateway',
                        lambda: SimpleNamespace(open_chat=lambda _: gateway))
    monkeypatch.setattr(stream_setup, '_prepare_request_context', lambda *_: base.tool_context)
    original = h.db.table
    changes = iter(states)
    reads = []

    def table(name):
        if name == 'organizations':
            reads.append(name)
            state = next(changes)
            if isinstance(state, Exception):
                raise state
            h.db.rows[name]['features'] = {'skill_chat_creation_enabled': state}
        return original(name)

    h.db.table = table
    checkpoint = {'messages': base.messages} if replay else None
    if replay:
        r.checkpoint_base[content_tools.STATE] = {'task_id': r.task_id, 'names': sorted(EDIT)}
    p = await stream_setup.prepare_chat_stream(handler=h, content=[], user_id=q.user_id,
        conversation_id=q.conversation_id, task_id=q.task_id, model_id='isolated',
        permission_mode='auto', needs_google_search=False, params={}, context_anchor=None,
        replay_context=checkpoint, cancellation_event=r.cancellation_event)
    assert "file_search" in p.core_tools
    assert all(isinstance(name, str) for name in p.core_tools)
    seen = []

    async def stream(**kwargs):
        seen.append({t['function']['name'] for t in kwargs['tools']})
        if len(seen) < 3:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'n{len(seen)}',
                name='update_task_plan', arguments_delta=json.dumps({'steps': [
                    {'step': f'查询资料{len(seen)}', 'status': 'in_progress'}]}))])
            yield StreamChunk(finish_reason='tool_calls')
        else:
            assert kwargs['messages'][-1]['content'] == CONTRACT
            yield StreamChunk(content=OPEN + '\n请指定要处理的图片？', finish_reason='stop')

    await run_content_loop(r, p, h, q, stream)
    assert [len(s & EDIT) for s in seen] == counts
    assert ['file_search' in s for s in seen] == files
    assert len(reads) == 3


@pytest.mark.asyncio
async def test_lookup(monkeypatch):
    r, p, h, q, identity = setup(monkeypatch, [(False, False)] * 2)
    p.content_controls_available = True
    p.content_visible_tools = {name: {'name': name} for name in EDIT}
    await execute(r, p, h, q, [call('find_available_tools', {'query': query}, str(i))
                              for i, query in enumerate(['prepare_skill_draft', 'skill'])])
    results = [json.loads(m['content']) for m in p.messages if m['role'] == 'tool']
    assert len(results) == 2
    assert all(result['status'] != 'ready' and not EDIT.intersection(
        item['name'] for item in result['tools']) for result in results)
    assert identity.call_count == 1
    assert not EDIT.intersection(content_tools.checkpoint_state(r).get('names', ()))


@pytest.mark.parametrize('group,member,allowed', [
    ('group', 'active', True), ('other', 'active', False), ('group', 'inactive', False),
])
async def test_channel_scope(monkeypatch, group, member, allowed):
    from services.handlers.chat.execution_scope import ExecutionScope

    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    _, p, h, _ = case()
    h.db = admin_db()
    h.db.rows['org_members']['status'] = member
    h.db.rows['conversations'].update(user_id=None, scope_type='channel', source='wecom', scope_id=group)
    h.execution_scope = ExecutionScope('actor-1', 'channel', 'workspace', False, 'group')
    h._workspace_user_id = 'workspace'
    h._personal_context_allowed = False
    p.execution_context = facts.chat_context(h, user_id='actor-1', conversation_id='conversation-1',
        task_id='task', permission_mode='auto')
    registry = build_legacy_catalog()
    current = await current_tool_context(h, p, registry)
    for name in ('web_search', 'file_search'):
        assert registry.check_access(name, current, policy=ToolPolicy(registry)).allowed is allowed
    assert not current.personal_context_allowed


@pytest.mark.parametrize('lock', ['plan', 'skill', 'host', 'snapshot'])
async def test_ceiling(monkeypatch, lock):
    from services.handlers.chat.execution_engine import _apply_skill_context
    from tests.test_skill_runtime_actor import activate, state

    _, p, h, _, _ = setup(monkeypatch, [(False, True)])
    if lock == 'plan':
        p.permission.enter_plan()
    elif lock == 'skill':
        skills = state()
        await skills.initialize()
        assert (await skills.activate(activate()))["ok"]
        _apply_skill_context(p, skills)
    elif lock == 'snapshot':
        p.execution_context = replace(p.execution_context, authorization_snapshot={'allowed_tools': ['file_search']})
    else:
        p.execution_context = replace(p.execution_context, authorization_snapshot={'access_denied_reason': 'host'})
    p.execution_context = replace(p.execution_context, feature_flags={
        **p.execution_context.feature_flags, 'knowledge_refs_present': True})
    registry = build_legacy_catalog()
    current = await current_tool_context(h, p, registry)
    assert current.feature_flags['knowledge_refs_present']
    assert not any(registry.check_access(name, current, policy=ToolPolicy(registry)).allowed for name in EDIT)


async def test_stale_draft_denied(monkeypatch):
    from tests.tool_runtime_support import MockHandlerExecutor

    monkeypatch.setattr(get_settings(), 'skill_catalog_enabled', True)
    monkeypatch.setattr(get_settings(), 'skill_chat_creation_enabled', True)
    executor = MockHandlerExecutor(agent_domain='general', user_id='actor-1', org_id='org-1',
                                   conversation_id='conversation-1')
    executor.db = admin_db()
    executor.db.rows['organizations']['features'] = {'skill_chat_creation_enabled': False}
    result = await executor.tool_runtime.execute('prepare_skill_draft',
        {'name': '商品图 Skill', 'body': '参考图拆解并生成五条视角提示词。'}, call_id='stale')
    assert 'org_members' in executor.db.queried
    assert not result.execution.handler_started
    executor.handler.assert_not_awaited()


async def test_membership_lost_while_waiting(monkeypatch, tmp_path):
    from tests.tool_runtime_support import MockHandlerExecutor
    from tests.test_tool_production_integration import existing_files

    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(get_settings(), 'file_workspace_enabled', True)
    existing_files(tmp_path, 'delete.txt')
    executor = MockHandlerExecutor(agent_domain='general', task_id='task1')

    async def approve(*_):
        executor.db.active = False
        return True

    executor.tool_confirmer = AsyncMock(side_effect=approve)
    result = await executor.tool_runtime.execute('file_delete', {'files': ['delete.txt']}, call_id='wait')
    executor.tool_confirmer.assert_awaited_once()
    assert not result.execution.handler_started
    executor.handler.assert_not_awaited()


async def test_lookup_keeps_visible_control_and_business_schema(monkeypatch):
    r, p, h, q, identity = setup(monkeypatch, [(False, False)])
    p.content_controls_available = True
    p.content_visible_tools = {
        name: {'name': name, 'parameters': {'enum': ['current']}}
        for name in (content_tools.READ, 'file_search')
    }
    await execute(r, p, h, q, [call(content_tools.DISCOVER, {'query': name}, str(i))
                              for i, name in enumerate(p.content_visible_tools)])
    results = [json.loads(m['content']) for m in p.messages if m['role'] == 'tool']
    assert results == [{'ok': True, 'status': 'ready', 'tools': [schema]}
                       for schema in p.content_visible_tools.values()]
    assert identity.call_count == 1


async def test_required_permissions_recover_without_changing_host(monkeypatch):
    _, p, h, _, identity = setup(monkeypatch, [(False, True)] * 2)
    p.execution_context = replace(p.execution_context, authorization_snapshot={
        'required_permissions': ['read_a', 'read_b']})
    checks = AsyncMock(side_effect=[{'read_a'}, {'read_a', 'read_b'}])
    monkeypatch.setattr('services.permissions.checker.PermissionChecker.check_many', checks)
    registry = build_legacy_catalog()
    denied = await current_tool_context(h, p, registry)
    allowed = await current_tool_context(h, p, registry)
    assert denied.authorization_snapshot['access_denied_reason'] == 'business_permission_required'
    assert not allowed.authorization_snapshot.get('access_denied_reason')
    assert not p.execution_context.authorization_snapshot.get('permissions')
    assert checks.await_count == identity.call_count == 2


async def test_initial_selection_and_live_projection(monkeypatch):
    from services.tools import ToolSpec, catalog
    from services.handlers.chat.tool_loop import prepare_tool_turn
    from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
    import config.chat_tools
    import config.tool_domains

    _, p, h, _, identity = setup(monkeypatch, [(True, True), (True, False), (True, True)])
    p.execution_context = replace(p.execution_context, org_id="org")
    batch = AsyncMock()
    monkeypatch.setattr(facts, "_read_permissions", batch)
    build = Mock(wraps=catalog.build_specs)
    monkeypatch.setattr(catalog, "build_specs", build)
    projected = []
    original = ToolSpec.to_schema

    def project(spec):
        projected.append(spec.name)
        return original(spec)

    monkeypatch.setattr(ToolSpec, "to_schema", project)
    p.permission, p.core_tools = stream_setup._prepare_permission_and_tools(
        "auto", h.org_id, True, execution_context=p.execution_context, names_only=True,
    )
    assert build.call_count == 1 and not projected and not identity.called
    adapter = DashScopeChatAdapter("offline", "qwen3.8-flash")
    for turn, expected in enumerate((EDIT, set(), EDIT)):
        projected.clear()
        registry = build_legacy_catalog()
        context = await current_tool_context(h, p, registry)
        tools = prepare_tool_turn(
            registry=registry, core_tools=p.core_tools, execution_context=context,
            discovered_names={"generate_video"} if turn else set(), org_id=h.org_id,
            turn=turn, messages=[], tool_context=None, permission=p.permission,
        )
        names = [t["function"]["name"] for t in tools]
        assert names == sorted(set(names))
        assert set(names) & EDIT == expected
        assert "file_search" in names and ("generate_video" in names) == bool(turn)
        assert batch.await_count == identity.call_count == turn + 1
        body = adapter._request_body(
            [{"role": "user", "content": "查询资料"}], stream=True, tools=tools,
            reasoning_effort=None, thinking_mode="disabled",
        )
        assert "response_format" not in body and body["tools"] == tools
        assert projected == names and build.call_count == turn + 2
        tools[0]["function"]["name"] = "modified"


def test_turn_distinguishes_omitted_empty_and_legacy_selection():
    from services.handlers.chat.tool_loop import prepare_tool_turn
    from services.handlers.permission_mode import PermissionMode

    context = facts.catalog_context("org", "auto")
    context = replace(context, feature_flags={"file_workspace_enabled": True})

    def turn(selection):
        return prepare_tool_turn(
            core_tools=selection, execution_context=context, discovered_names=set(),
            org_id="org", turn=0, messages=[], tool_context=None, permission=PermissionMode("auto"),
        )

    default = turn(None)
    file_tool = next(t for t in default if t["function"]["name"] == "file_search")
    assert turn([]) == []
    assert turn([file_tool]) == turn(["file_search"]) == [file_tool]
    file_tool["function"]["parameters"].clear()
    assert turn(["file_search"])[0]["function"]["parameters"]
