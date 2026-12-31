"""Known action eligibility, before sampling and at the real execution boundary."""
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from services.agent.agent_reach.contracts import READ_ACTIONS, WRITE_ACTIONS, ReachRequest
from services.handlers.chat.content_tools import discover, DISCOVER
from services.tools import LegacyAdvertisement, ToolPolicy, build_legacy_catalog
from services.tools.model_contracts import project_model_tool
from tests.test_consumed_dispatch import sampling_session, paired, MESSAGES
from tests.test_tool_policy import context
from tests.tool_runtime_support import MockHandlerExecutor

REACH = 'agent_reach'
TASK = 'manage_scheduled_task'
NAMES = (REACH, TASK)
ACCOUNT = '00000000-0000-0000-0000-000000000001'
CHANGES = {'create', 'update', 'pause', 'resume', 'delete'}


def request(action):
    args = dict(action=action, task='查询')
    if action == 'set_like':
        args['liked'] = False
    if action == 'search':
        args['query'] = '新闻'
    if action in WRITE_ACTIONS:
        args.update(platform='xiaohongshu', connection_id=ACCOUNT)
    if action in {'read', 'transcript', 'read_comments', 'create_comment', 'set_like'}:
        args['url'] = 'https://www.xiaohongshu.com/explore/1234567890'
    if action in {'create_post', 'create_comment', 'upload_video'}:
        args['content'] = '正文'
    if action in {'create_post', 'upload_video'}:
        args.update(title='标题', visibility='private', media=[
            dict(name='fixture', resource_ref='fref1_fixture', role='image' if action == 'create_post' else 'video')])
    return args


def scope(mode='interactive', *, direct=False, **kw):
    return context(execution_mode=mode, task_id='task', call_id=None,
                   feature_flags={'agent_reach_enabled': True, 'scheduled_task_direct_enabled': direct},
                   authorized_tool_names=frozenset(NAMES), authorization_snapshot={'allowed_tools': NAMES}, **kw)


def schemas(registry, ctx):
    resolved = registry.resolve(ctx, policy=ToolPolicy(registry),
                                advertisement=LegacyAdvertisement(NAMES, registry=registry))
    return {t['function']['name']: project_model_tool(t)['function'] for t in resolved.advertised_schemas()}


@pytest.mark.parametrize('ctx', [
    scope(), scope(direct=True), scope(direct=True, entrypoint='legacy_internal'),
    scope(confirmation_available=False), scope(direct=True, permission_mode='plan'),
    replace(scope(), conversation_id=None, task_id=None),
    scope('scheduled', direct=True), scope('preflight'), scope('scheduled', action_limit='read'),
    scope(action_limit='read'), scope(action_limit='read', direct=True), scope(action_limit='explain'),
    replace(scope(), authorized_tool_names=frozenset({TASK})),
    replace(scope(), authorization_snapshot={'allowed_tools': []}),
])
def test_public_and_execution_actions(ctx):
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    with patch.object(ToolPolicy, 'decide', side_effect=AssertionError('trial call')):
        shown = schemas(registry, ctx)
        candidates = {n: discover(ctx, n, registry=registry) for n in NAMES}
    for name, actions in ((REACH, READ_ACTIONS | WRITE_ACTIONS), (TASK, CHANGES | {'list'})):
        decisions = {a: policy.decide(name, replace(ctx, call_id='real'),
                     request(a) if name == REACH else {'action': a}) for a in actions}
        expected = {a for a, d in decisions.items() if d.outcome != 'deny'}
        assert bool(candidates[name]) == (name in shown) == bool(expected)
        if not expected:
            continue
        f = shown[name]
        props = f['parameters']['properties']
        assert set(props['action']['enum']) == expected
        assert candidates[name][0]['description'] == f['description'].splitlines()[0][:240]
        if name == REACH:
            assert (set(props) & {'media', 'content', 'visibility', 'title', 'category_id', 'original', 'tags', 'source_url'}) == (
                {'media', 'content', 'visibility', 'title', 'category_id', 'original', 'tags', 'source_url'}
                if 'create_post' in expected else set())
            assert ('liked' in props) == ('set_like' in expected)
            assert {'task', 'connection_id', 'url', 'url_ref', 'page', 'cursor'} <= props.keys()
            for a in actions - expected:
                assert a not in str(f)
            if not expected & WRITE_ACTIONS:
                assert expected == READ_ACTIONS
                assert not any(word in str(f) for word in ('点赞', '投稿', '发布', '写操作'))
        elif expected == {'list'}:
            assert set(props) == {'action'}
            assert all(a not in str(f) for a in CHANGES)
        else:
            assert expected == actions and decisions['list'].operation == 'read'
            direct = ctx == scope(direct=True)
            assert all(decisions[a].operation == ('business_write' if direct else 'proposal') for a in CHANGES)
            assert ('申请提交' in f['description']) == direct
            assert '确认表单' in f['description'] and 'awaiting_approval' in f['description']


async def test_concurrent_and_changed_scopes_do_not_change_static_spec():
    registry = build_legacy_catalog()
    original = [registry.require(n).to_schema() for n in NAMES]
    full, read = scope(), scope(action_limit='read')
    a, b = await asyncio.gather(*(asyncio.to_thread(schemas, registry, c) for c in (full, read)))
    b[REACH]['parameters']['properties'].clear()
    assert schemas(registry, full) == a
    assert schemas(registry, read) != b
    assert [registry.require(n).to_schema() for n in NAMES] == original


@pytest.mark.parametrize('mode', ['scheduled', 'preflight'])
async def test_provider_cannot_add_background_writes(monkeypatch, mode):
    from core.config import get_settings
    from tests.test_tool_loop_parallel import _make_executor, _make_hook_ctx
    from services.agent.agent_reach.service import resolve
    monkeypatch.setattr(get_settings(), 'agent_reach_enabled', True)
    exe = MockHandlerExecutor(agent_domain='general', execution_mode=mode, task_id='task',
        allowed_tool_names={REACH}, tool_policy_snapshot={'allowed_tools': [REACH]})
    loop = _make_executor()
    loop.executor = exe
    wire, messages, actual = [], list(MESSAGES), []
    calls = [(a, REACH, request(a)) for a in sorted(WRITE_ACTIONS)] + [
        ('auto', REACH, dict(task='点赞并发布', platform='github', action='auto'))]
    loop.model_gateway = sampling_session(calls, wire, 'ordinary')
    try:
        await loop.run(messages, exe.tool_runtime.advertised([REACH]), actual, _make_hook_ctx())
    finally:
        await loop.model_gateway.close()
    assert set(wire[0]['tools'][0]['function']['parameters']['properties']['action']['enum']) == READ_ACTIONS
    exe.handler.assert_awaited_once()
    req = ReachRequest.model_validate(exe.handler.await_args.args[1])
    from services.agent.agent_reach.contracts import ReachError
    with pytest.raises(ReachError) as rejected:
        resolve(req)
    assert rejected.value.code == 'QUERY_REQUIRED'
    scoped = resolve(req.model_copy(update={'query': 'public'}))
    assert scoped.action == 'search' and scoped.query == 'public'
    receipts = paired(messages)
    assert all(json.loads(receipts[a])['submission_state'] == 'not_dispatched' for a in WRITE_ACTIONS)


@pytest.mark.parametrize('direct', [False, True])
@pytest.mark.parametrize('lookup_batch', [True, False])
async def test_readonly_task_wire_lookup_and_dispatch(monkeypatch, direct, lookup_batch):
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_request_action_limit import route
    from tests.tool_runtime_support import IdentityDB
    text = '请实际查询该任务的当前配置并展示变更确认，未确认前不要修改。'
    r, p, h, q, _ = await route(monkeypatch, text, 'read', chat=True)
    r.wait_for_command = asyncio.Event().wait
    h.org_id = 'org'
    h.db = IdentityDB(q.user_id, h.org_id)
    p.execution_context = replace(p.execution_context, org_id=h.org_id,
        feature_flags={**p.execution_context.feature_flags, 'scheduled_task_direct_enabled': direct})
    p.core_tools = [TASK]
    wire = []
    calls = [('lookup', DISCOVER, {'query': TASK}), ('read', TASK, {'action': 'list'}),
             ('edit', TASK, {'action': 'update', 'task_id': 'task', 'definition': {'time_str': '09:05'}})]
    if not lookup_batch:
        calls.pop(0)
    p.model_gateway, p.stream_kwargs = sampling_session(calls, wire, 'ordinary'), {}
    async def dispatch(batch, *_args, **kwargs):
        assert kwargs['action_limit'] == 'read'
        return [(entry, '09:00', False, '09:00') for entry in batch]
    h._execute_tool_calls = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    sink = CollectingExecutionSink()
    events = []

    async def record(block):
        events.append(dict(block))

    sink.on_block = sink.on_block_update = record
    try:
        await _run_loop(handler=h, request=q, prepared=p, cancellation_event=r.cancellation_event,
                        sink=sink, totals=StreamTotals(), blocks=[], runtime=r)
    finally:
        await p.model_gateway.close()
    offered = [t['function'] for t in wire[0]['tools'] if t['function']['name'] == TASK]
    receipts = paired(p.messages)
    *lookups, read, edit = [receipts[c["id"]] for m in p.messages for c in m.get("tool_calls", [])]
    assert len(offered) == 1 and set(offered[0]['parameters']['properties']) == {'action'}
    assert 'REQUEST_ACTION_RESTRICTED' in edit
    edit_id = next(key for key, value in receipts.items() if value == edit)
    assert [b['status'] for b in events if b.get('tool_call_id') == edit_id] == ['error']
    if lookup_batch:
        assert json.loads(lookups[0])['tools'] == offered
        # Mixed action tools are not static independent reads.
        assert 'CHAT_CONTENT_CONTROL_BARRIER' in read
        h._execute_tool_calls.assert_not_awaited()
        return
    h._execute_tool_calls.assert_awaited_once()
    call, = h._execute_tool_calls.await_args.args[0]
    assert json.loads(call['arguments']) == {'action': 'list'}
    assert '09:00' in read
    assert any(b.get('tool_call_id') == call['id'] and b['status'] == 'running' for b in events)


@pytest.mark.parametrize('pin', [None, REACH, 'file_search'])
async def test_planner_summary_matches_ceiling_without_schema_copy(monkeypatch, pin):
    from core.config import get_settings
    from services.scheduler.scheduled_task_workflow import preflight_allowed_tool_names, create_plan
    from services.tools import ToolSpec, ToolRegistry
    from tests.test_scheduled_skill_snapshots import snapshot, Source, item
    for flag in ('agent_reach_enabled', 'file_workspace_enabled', 'sandbox_enabled'):
        monkeypatch.setattr(get_settings(), flag, True)
    names = preflight_allowed_tool_names('org')
    assert type(names) is set and REACH in names and TASK not in names
    target = pin or REACH
    definition = dict(name='订阅', prompt='读取资料', schedule_type='daily', timeout_sec=180)
    if pin:
        pins = snapshot(Source([item(tools=[pin], execution_modes=('scheduled',))]))
        pins['skills'][0]['allowed_tool_names'] = [pin]
        definition['skill_revision_snapshot'] = pins
    seen, copies, resolutions = {}, [], []
    async def stream_chat(**kwargs):
        tools = json.loads(kwargs['messages'][-1]['content'])['available_tools']
        seen.update((t['name'], t['description']) for t in tools)
        plan = dict(objective='查询', steps=[dict(tools=[target], required=True)],
                    output_contract={'allow_empty_result': False,
                                     'goals': [{'id': 'lookup', 'kind': 'result'}],
                                     'required_evidence': ['lookup']})
        yield SimpleNamespace(content=json.dumps(plan), prompt_tokens=1, completion_tokens=1, finish_reason='stop')
    session = SimpleNamespace(stream_chat=stream_chat, close=AsyncMock())
    original, resolve = ToolSpec.to_schema, ToolRegistry.resolve
    def count(spec, *args, **kw):
        copies.append(spec.name)
        return original(spec, *args, **kw)
    def tally(registry, *args, **kw):
        resolutions.append(registry)
        return resolve(registry, *args, **kw)
    with patch('services.model_gateway.get_model_gateway', return_value=Mock(open_chat=Mock(return_value=session))), \
            patch.object(ToolSpec, 'to_schema', count), patch.object(ToolRegistry, 'resolve', tally):
        _, policy = await create_plan(db=Mock(), org_id='org', definition=definition)
    registry, = resolutions
    session.close.assert_awaited_once()
    assert policy.allowed_tools == {target} and set(seen) == ({pin} if pin else names)
    assert sorted(copies) == sorted(seen)  # CapabilityRegistry in validate_plan, once per available tool.
    for name, description in seen.items():
        assert len(description) <= 280
        if name == REACH:
            assert all(action in description for action in READ_ACTIONS)
            assert not any(action in description for action in WRITE_ACTIONS)
        else:
            assert description == registry.require(name).schema['function']['description'][:280]


def test_exact_approved_payload_is_worker_only():
    from services.social_ops.publish_worker import ScheduledPublishGrant, authorization
    now = datetime.now(timezone.utc)
    args = dict(request('create_post'), task='操作者确认后立即发布当前图文包', tags=[])
    row = dict(id='task', org_id='org', owner_id='actor', connection_id=ACCOUNT, credential_version=1,
        content_id='content', revision=1, approval_hash='approval', state='preparing',
        payload={'data': {'title': args['title'], 'body': args['content'], 'tags': [], 'assets': ['a']}},
        visibility='private', scheduled_at=now, schedule_timezone='Asia/Shanghai',
        authorized_until=now + timedelta(hours=1), lease_expires_at=now + timedelta(minutes=1))
    row['grant_hash'] = authorization(row)
    grant = ScheduledPublishGrant(SimpleNamespace(scope=scope()), 'task', 'lease', media=args['media'])
    grant.snapshot = row
    ctx = replace(scope('scheduled'), entrypoint='social_ops_scheduled', conversation_id=None,
                  call_id='social-publish:task', authorized_tool_names=frozenset({REACH}), scheduled_publish_grant=grant)
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    assert not schemas(registry, ctx)
    assert policy.decide(REACH, ctx, args).outcome == 'allow'
    for change in (dict(platform='twitter'), dict(connection_id=ACCOUNT[:-1]+'2'), dict(content='另一篇'),
                   dict(url='https://www.xiaohongshu.com/explore/1234567890'),
                   dict(media=[dict(args['media'][0], resource_ref='fref1_changed')])):
        assert policy.decide(REACH, ctx, {**args, **change}).outcome == 'deny'
    grant.sent = True
    assert policy.decide(REACH, ctx, args).outcome == 'deny'


@pytest.mark.parametrize('mode', ['scheduled', 'preflight', 'interactive'])
async def test_runtime_all_reach_actions(monkeypatch, mode):
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'agent_reach_enabled', True)
    confirm = AsyncMock(return_value=True)
    exe = MockHandlerExecutor(agent_domain='general', execution_mode=mode, task_id='task',
        tool_entrypoint='model', tool_confirmer=confirm,
        allowed_tool_names={REACH}, tool_policy_snapshot={'allowed_tools': [REACH]})
    offered, = exe.tool_runtime.advertised([REACH])
    assert not exe.db.reads
    actions = offered['function']['parameters']['properties']['action']['enum']
    for action in sorted(READ_ACTIONS | WRITE_ACTIONS):
        exe.handler.reset_mock()
        confirm.reset_mock()
        result = await exe.tool_runtime.execute(REACH, request(action), call_id=action)
        legal = action in READ_ACTIONS or mode == 'interactive'
        assert (action in actions) == legal
        assert exe.handler.await_count == int(legal), (action, result)
        assert confirm.await_count == int(legal and action in WRITE_ACTIONS and action != 'set_like')


@pytest.mark.parametrize('direct,entry', [(True, 'model'), (False, 'model'), (True, 'legacy_internal')])
@pytest.mark.parametrize('limit', [None, 'read'])
async def test_task_handler_uses_dispatch_identity(monkeypatch, direct, entry, limit):
    from core.config import get_settings
    from services.agent.tool_executor import ToolExecutor
    from services.scheduler.chat_task_manager import ChatTaskManager
    from tests.tool_runtime_support import IdentityDB
    monkeypatch.setattr(get_settings(), 'scheduled_task_direct_enabled', direct)
    exe = ToolExecutor(IdentityDB(), 'u1', 'c1', 'o1', tool_entrypoint=entry)
    exe.action_limit = limit
    seen = []
    async def record(manager, action, args):
        seen.append((manager.submission_mode, manager.idempotency_key, action))
        return {'type': 'text', 'text': '回执'}
    monkeypatch.setattr(ChatTaskManager, 'handle', record)
    for name in sorted(CHANGES | {'list'}):
        seen.clear()
        args = {'action': name}
        if name not in ('list', 'create'):
            args['task_id'] = 'task-a'
        if name in ('create', 'update'):
            args['definition'] = {'time_str': '09:05'}
        result = await exe.tool_runtime.execute(TASK, args, call_id='real-' + name)
        if limit and name != 'list':
            assert not seen and not result.execution.handler_started
        elif direct and entry == 'model':
            assert seen == [('apply_if_allowed', 'task-chat:u1:c1:real-' + name, name)]
        else:
            assert seen == [('proposal', None, name)]
    seen.clear()
    await exe._manage_scheduled_task({'action': 'list'})
    assert seen == [('proposal', None, 'list')]


async def test_list_summary_does_not_select_same_name_or_change_time():
    from services.scheduler.chat_task_manager import ChatTaskManager
    from tests.test_scheduled_task_structured_input import TASK as sample
    db, query = Mock(), Mock()
    db.table.return_value = query
    for method in ('select', 'eq', 'order', 'limit', 'ilike', 'is_'):
        getattr(query, method).return_value = query
    rows = [dict(sample, id=key, name='AI新闻验收测试', cron_expr='0 9 * * *')
            for key in ('12345678-abcd', '87654321-abcd')]
    query.execute.return_value = SimpleNamespace(data=rows)
    manager = ChatTaskManager(db, 'u1', 'o1', structured_input=True, submission_mode='apply_if_allowed')
    with patch("services.permissions.checker.check_permission", AsyncMock(return_value=True)):
        summary = await manager.handle('list', {'action': 'list'})
    assert '09:00' in summary['text'] and '12345678' in summary['text']
    assert 'timezone' not in query.select.call_args.args[0] and 'revision' not in query.select.call_args.args[0]
    with patch.object(manager, '_begin_request', AsyncMock()) as submit:
        answer = await manager.handle('update', {'task_name': rows[0]['name'], 'definition': {'time_str': '09:05'}})
        assert '请先选择' in answer['text'] and all(r['id'] in answer['text'] for r in rows)
        submit.assert_not_awaited()
    assert all(r['cron_expr'] == '0 9 * * *' for r in rows)
    assert not query.update.called and not query.delete.called


@pytest.mark.parametrize('words,stage,expected', [
    ('请读取刚上传的Excel，汇总总金额，并分别按月份和品类计算金额合计。', None, 1),
    ('只看列名，暂不做计算', 'partial_read', 0),
    ('先告诉我你准备怎么分析，等我确认后再执行。', 'explain', 0),
    ('允许读取，暂不执行', 'read', 0),
    ('我确认执行分析', None, 1),
])
async def test_recorded_input_with_fixed_router_output(monkeypatch, words, stage, expected):
    from tests.test_request_action_limit import route, check_analysis
    from services.task_execution.request_window import action_limit
    r, p, h, q, _ = await route(monkeypatch, words, stage)
    assert action_limit(r, q) == stage
    await check_analysis(monkeypatch, r, p, h, q, expected=expected)


@pytest.mark.parametrize('limit', [None, 'read'])
async def test_draft_and_strict_read_stay_distinct(monkeypatch, limit):
    from services.task_execution import content_objects as co, request_resolution as rr
    from tests.test_response_evidence import routed
    from tests.test_prompt_items_delivery import delivery_document, TEXTS
    from tests.test_model_directed_loop import execute, call
    words = '严格只读，不保存稿件，不执行。' if limit else '允许保存稿件，暂不执行。'
    r, p, h, q = await routed(monkeypatch, 2, True, 'write', words, limit=limit, deliveries=['document'])
    await execute(r, p, h, q, [call(co.SAVE, dict(document=delivery_document(TEXTS[:2]),
                                                continue_execution=True), 'register')])
    if limit:
        assert 'REQUEST_ACTION_RESTRICTED' in str(p.messages[-1]['content'])
        assert not r.task_execution_state or not r.task_execution_state.artifacts
    else:
        assert len(co.catalog(r.task_execution_state)) == 1
        assert rr.check_image_execution(r, q)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('direct', [False, True])
async def test_difference_request_uses_only_bound_scope(monkeypatch, direct):
    from tests.test_request_action_limit import route
    from services.task_execution.request_window import action_limit
    text = ('请将已有定时任务“AI新闻验收测试”的执行时间从每天09:00调整为每天09:05（北京时间），'
            '只修改执行时间，任务内容、授权范围和推送对象保持不变。请先展示变更确认，不要直接执行。')
    registry = build_legacy_catalog()
    for stage in ('partial_read', 'read'):
        r, _, _, q, _ = await route(monkeypatch, text, stage, chat=True)
        ctx = scope(direct=direct, action_limit=action_limit(r, q))
        assert ctx.action_limit == stage
        f = schemas(registry, ctx).get(TASK)
        if stage == 'partial_read':
            assert not f and not discover(ctx, TASK, registry=registry)
        else:
            assert f['parameters']['properties']['action']['enum'] == ['list']
        assert ToolPolicy(registry).decide(TASK, replace(ctx, call_id='edit'),
            {'action': 'update', 'task_id': 'task-a', 'definition': {'time_str': '09:05'}}).outcome == 'deny'


def test_schema_projection_uses_resolving_policy_without_trial_or_second_access():
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    result = registry.resolve(scope(), policy=policy, advertisement=LegacyAdvertisement(NAMES, registry=registry))
    with patch.object(policy, 'resolve_access', side_effect=AssertionError('duplicate access')), \
            patch.object(policy, 'decide', side_effect=AssertionError('trial execution')), \
            patch.object(policy, 'offered_actions', wraps=policy.offered_actions) as project:
        assert len(result.advertised_schemas()) == 2
        assert sorted(c.args[0].name for c in project.call_args_list) == sorted(NAMES)


@pytest.mark.parametrize('revoked, typed', [(False, True), (True, True), (False, False)])
async def test_preflight_adapter_respects_frozen_release(monkeypatch, revoked, typed):
    """Use the full preflight agent, without creating a draft or contacting a platform."""
    from core.config import get_settings
    from services.agent.agent_result import AgentResult
    from services.agent.scheduled_task_agent import ScheduledTaskAgent
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeAdapter, PreflightRequest
    from tests.test_scheduled_task_agent_integration import make_task

    monkeypatch.setattr(get_settings(), 'agent_reach_enabled', True)
    task = make_task(execution_policy={'version': 1, 'allowed_tools': [REACH], 'required_tools': [REACH]})
    adapter = ScheduledTaskChangeAdapter(Mock(), user_id=task['user_id'], org_id=task['org_id'])
    ctx = SimpleNamespace(operation='create', resource_id=task['id'], proposed_snapshot=task,
                          policy_snapshot={}, plan_snapshot={}, tool_policy_snapshot=task['execution_policy'])
    wire, executors = [], []
    session = sampling_session([('read', REACH, request('list_connections'))], wire, 'ordinary')

    def executor(db, **kwargs):
        instance = MockHandlerExecutor(**kwargs)
        # list_connections returns a typed non-empty account result. The same
        # summary alone cannot certify a successful required step.
        summary = '当前组织可用账号：' + json.dumps([dict(
            id=ACCOUNT, platform='dy', account_id='demo', display_name='fixture')], ensure_ascii=False)
        instance.handler.return_value = AgentResult(
            summary=summary, source=REACH, status='success') if typed else summary
        executors.append(instance)
        if revoked:
            instance.db.active = False
        return instance

    with (
        patch('services.model_gateway.get_model_gateway') as gateway,
        patch('services.agent.tool_executor.ToolExecutor', side_effect=executor),
        patch.object(ScheduledTaskAgent, '_prepare_history_directory', AsyncMock()),
        patch.object(ScheduledTaskAgent, '_prepare_template', AsyncMock()),
        patch.object(ScheduledTaskAgent, '_generate_summary', AsyncMock(return_value='摘要')),
        patch('core.workspace.resolve_staging_dir', return_value='/tmp/staging'),
    ):
        gateway.return_value.open_chat.return_value = session
        result = await adapter.preflight(PreflightRequest(context=ctx))
    exe, = executors
    assert exe.execution_mode == 'preflight' and set(exe.allowed_tool_names) == {REACH}
    if revoked:
        assert not result.passed and not wire
        exe.handler.assert_not_awaited()
    else:
        assert result.result['full_run'], result
        if typed:
            assert result.passed, result
        else:
            assert not result.passed and 'required_tools_missing:agent_reach' in result.reasons
        exe.handler.assert_awaited_once()
        for body in wire:
            tool, = body['tools']
            assert tool['function']['name'] == REACH
            assert set(tool['function']['parameters']['properties']['action']['enum']) == READ_ACTIONS
