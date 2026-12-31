"""Fresh Actor input, checkpoint and dispatch boundaries. No external IO."""
import asyncio
import copy
import hashlib
import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.conversation_commands import SafePoint
from services.handlers.chat import execution_engine as engine
from services.task_execution import request_resolution as rr, request_window as window, user_changes as inbox
from services.task_execution.contracts import TaskError
from tests.test_chat_input_facts import fresh_host

CURRENT = dict(kind='current', basis='current_input')


def setup(text='核对原始数据'):
    r, p, h, q, _ = fresh_host(text)
    r._content_delivery_request = q
    r.chat_input_facts = window.chat_input(r, q, p.execution_context)
    return r, p, h, q


def change(r, text, *, attached=False, delivered=False):
    return inbox.UserChange(event_id=uuid4(), owner_task_id=r.task_id, message=text,
        message_sha256=hashlib.sha256(text.encode()).hexdigest(), delivered=delivered,
        attachments=[dict(kind='file', workspace_path='a.xlsx', resource_ref='fref1_private')] if attached else [])


def capture(r, *events):
    old = r.task_user_changes
    incoming = inbox.UserChanges(root_task_id=r.task_id, items=(*(old.items if old else ()), *events))
    r.task_user_changes = inbox.merge(old, incoming.model_dump(mode='json'), root_task_id=r.task_id)
    r._steer_messages.extend(event.message for event in events if not event.delivered)


@pytest.mark.asyncio
async def test_unselected_guard_and_unseen_delivery():
    r, p, _, q = setup()
    check = window.input_guard(r)
    assert check
    check()
    capture(r, change(r, '撤回上一次操作'))
    with pytest.raises(TaskError, match='TASK_USER_INPUT_CHANGED'):
        check()
    before = window.input_revision(r, q)
    pending = window.input_guard(r)
    await engine._inject_runtime_steers(r, p)
    assert window.input_revision(r, q) == before
    with pytest.raises(TaskError, match='TASK_USER_INPUT_CHANGED'):
        pending()
    with pytest.raises(TaskError, match='TASK_USER_INPUT_CHANGED'):
        window.input_guard(r)()
    r.task_direct_seen = tuple(str(i.event_id) for i in r.task_user_changes.items)
    window.input_guard(r)()


@pytest.mark.asyncio
async def test_delivery_refresh_and_distinct_equal_text():
    r, p, _, q = setup()
    text = '补充一下，销售额含税'
    capture(r, change(r, text), change(r, text))
    await engine._inject_runtime_steers(r, p)
    await engine._inject_runtime_steers(r, p)
    assert sum(m['content'] == text for m in p.messages) == 2
    assert r.chat_input_facts['host_bounds']['input_revision'] == window.input_revision(r, q)
    assert len(r.chat_input_facts['updates']) == 2
    assert all(i.delivered for i in r.task_user_changes.items)


@pytest.mark.asyncio
@pytest.mark.parametrize('exc', [RuntimeError, asyncio.CancelledError])
async def test_atomic_attachments(monkeypatch, exc):
    r, p, _, q = setup()
    from services.task_execution import steer_attachments
    capture(r, change(r, '第一份', attached=True), change(r, '第二份', attached=True))
    before = copy.deepcopy(p.messages)
    from unittest.mock import Mock
    monkeypatch.setattr(steer_attachments, 'project', Mock(side_effect=[('说明', []), exc()]))
    with pytest.raises(exc):
        await engine._inject_runtime_steers(r, p)
    assert not any(i.delivered for i in r.task_user_changes.items)
    assert r._steer_messages == ['第一份', '第二份'] and p.messages == before
    monkeypatch.setattr(steer_attachments, 'project', lambda *_a, **_k: ('说明', []))
    await engine._inject_runtime_steers(r, p)
    assert [m['content'] for m in p.messages[-2:]] == ['第一份说明', '第二份说明']
    assert 'fref1_private' not in str(r.chat_input_facts)
    assert r.chat_input_facts['host_bounds']['input_revision'] == window.input_revision(r, q)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', [None, 'resume'])
async def test_same_supplement_never_grants(stage):
    r, p, _, q = setup('执行前等我确认')
    capture(r, change(r, '补充一下，销售额含税'))
    await engine._inject_runtime_steers(r, p)
    window.bind_limit(r, q, stage, [], same_subject=True)
    assert window.action_limit(r, q) is None
    assert not rr.binding(r)


def test_inbox_order():
    r, *_ = setup()
    capture(r, change(r, '甲'), change(r, '乙'))
    raw = r.task_user_changes.model_dump(mode='json')
    raw['items'].reverse()
    with pytest.raises(TaskError):
        inbox.merge(r.task_user_changes, raw, root_task_id=r.task_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('cached', [False, True])
async def test_unbound_parallel_wait(monkeypatch, cached):
    from services.tools import ToolExecutionService, ToolCall, build_legacy_catalog
    r, p, _, q = setup()
    dispatch = AsyncMock()
    service = ToolExecutionService(build_legacy_catalog(), dispatch)
    ctx = replace(p.execution_context, check_input=window.input_guard(r), feature_flags={'file_workspace_enabled': True})
    both = asyncio.Barrier(3)
    release = asyncio.Event()

    async def pause(*args):
        await both.wait()
        await release.wait()
        return object() if cached else None

    tasks = [asyncio.create_task(service.execute(ToolCall(str(n), 'file_search', {'keyword': '销售'}),
                                                ctx, before_dispatch=pause)) for n in range(2)]
    await asyncio.wait_for(both.wait(), 3)
    capture(r, change(r, '撤回，不要再查'))
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(e, TaskError) and str(e) == 'TASK_USER_INPUT_CHANGED' for e in results)
    dispatch.dispatch.assert_not_called()


async def restored(r, p, q):
    from services.task_execution.direct_loop import restore_plan
    await r.safe_point(SafePoint.BEFORE_MODEL, replay_payload=engine._build_replay_context(p.messages, [], 0))
    payload = json.loads(json.dumps(r.checkpoint_base))
    new, prepared, h, _, _ = fresh_host(q.content[0].text)
    new.task_id, new.conversation_id, new.task_bootstrap = r.task_id, r.conversation_id, r.task_bootstrap
    new.checkpoint_base = copy.deepcopy(payload)
    prepared.execution_context = p.execution_context
    prepared.messages = copy.deepcopy(payload['messages'])
    from tests.tool_runtime_support import IdentityDB
    h.db = IdentityDB(q.user_id, None)
    new.task_user_changes = inbox.restore(payload, root_task_id=r.task_id, owner_task_id=r.task_id)
    if new.task_user_changes:
        new._steer_messages.extend(i.message for i in new.task_user_changes.items if not i.delivered)
    restore_plan(new, payload)
    replay = replace(q, replay_context=payload)
    new._content_delivery_request = replay
    new.chat_input_facts = window.chat_input(new, replay, prepared.execution_context)
    return new, prepared, h, replay


@pytest.mark.asyncio
@pytest.mark.parametrize('delivered', [False, True])
async def test_restore_event_once(delivered):
    r, p, _, q = setup()
    capture(r, change(r, '补充表名：销售'))
    if delivered:
        await engine._inject_runtime_steers(r, p)
    r, p, _, q = await restored(r, p, q)
    await engine._inject_runtime_steers(r, p)
    assert sum(m['content'] == '补充表名：销售' for m in p.messages) == 1
    assert r.chat_input_facts['updates'] == [dict(position=1, processed=False, attachments=[])]
    with pytest.raises(TaskError):
        window.input_guard(r)()


P2 = ('每天09:00改到09:05，先展示差异，确认前不要改。', '请先查询当前配置，说明变化与不变项。',
      '只查本平台，多个匹配列出供选择。')
SUMMARY = '请按月和品类汇总销售额，只在聊天里展示，不要导出。'


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['preview', 'sum', 'header', 'note', 'wait', 'revoked', 'before_tool', 'after_model', 'prior', 'sheet', 'cell', 'corrupt'])
@pytest.mark.parametrize('path', ['first', 'live', 'captured', 'delivered'])
async def test_chat_updates(monkeypatch, scenario, path):
    from core.config import get_settings
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    from tests.test_chat_input_facts import isolated_tools
    from services.agent.image.ecommerce_planner import workflow
    preview = scenario == 'preview'
    stage = {'preview': 'read', 'note': 'partial_read', 'wait': 'explain'}.get(scenario)
    texts = P2 if preview else (('等我确认再分析', '补充一下，销售额含税') if scenario == 'wait'
        else ('核对本地数据', SUMMARY) if scenario == 'sum' else ('只看列名', '表名叫销售' if scenario == 'note' else SUMMARY))
    r, p, h, q = setup(texts[-1] if path == 'first' else texts[0])
    legacy = scenario in ('prior', 'sheet', 'cell', 'corrupt')
    if legacy:
        texts = ('只看列名', {'sheet': '表名叫销售', 'cell': '只核对 D2'}.get(scenario, SUMMARY))
        r, p, h, q = setup(texts[-1] if path == 'first' else texts[0])
        if path != 'first':
            r.checkpoint_base[rr.KEY]={}
            # Original stored classifier output, not a host ceiling.
            r.checkpoint_base[rr.KEY]['action_limit'] = dict(stage='partial_read', source=q.context_anchor.input_message_id)
            if scenario == 'corrupt':
                r.checkpoint_base[rr.KEY]['action_limit']['source'] = 'missing'
    name = 'manage_scheduled_task' if preview else 'sum_values'
    args = {'action': 'list'} if preview else {'numbers': [10, 20, 30]}
    if path != 'first':
        for text in texts[1:]:
            capture(r, change(r, text))
            if path != 'captured':
                await engine._inject_runtime_steers(r, p)
            if path != 'live':
                r, p, h, q = await restored(r, p, q)
    registry = tools.build_legacy_catalog()
    specs, handlers, effects = isolated_tools('sum_values')
    for spec in specs:
        registry.register(spec)
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, registry)
    monkeypatch.setattr('services.permissions.checker.PermissionChecker.check_many',
                        AsyncMock(return_value={'fixture.calculate', 'scheduled_task.manage'}))
    if preview:
        from tests.tool_runtime_support import IdentityDB
        h.org_id = str(uuid4())
        h.db = IdentityDB(q.user_id, h.org_id)
        p.execution_context = replace(p.execution_context, org_id=h.org_id)
    p.execution_context = replace(p.execution_context, action_limit=stage,
        authorization_snapshot={'permissions': {'fixture.calculate': True, 'scheduled_task.manage': True}},
        authorized_tool_names=frozenset() if scenario == 'revoked' else frozenset({name}))
    p.core_tools = [registry.require(name).to_schema()]
    p.stream_kwargs = {}
    settings = get_settings().model_copy(update=dict(intent_router_enabled=True, skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    classify = AsyncMock(side_effect=AssertionError('no media in this request'))
    monkeypatch.setattr(workflow, 'classify_current_window', classify)
    calls, seen = [], []
    allowed = scenario not in ('wait', 'note', 'revoked')
    propose = allowed and scenario not in ('sheet', 'cell')
    service = tools.ToolExecutionService(registry, tools.ToolDispatcher(handlers))

    point = {'before_tool': SafePoint.BEFORE_TOOL, 'after_model': SafePoint.AFTER_MODEL}.get(scenario)
    if point:
        original = r.safe_point
        async def interrupt(at, **kwargs):
            if at == point and len(seen) == 1 and not r._steer_messages:
                capture(r, change(r, '这次撤回'))
            return await original(at, **kwargs)
        monkeypatch.setattr(r, 'safe_point', interrupt)

    async def model(**kwargs):
        offered = {t['function']['name'] for t in kwargs['tools']}
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        seen.append([m['content'] for m in kwargs['messages'] if m.get('role') == 'user'])
        assert (name in offered) == allowed
        if legacy:
            wire = next(m['content'] for m in kwargs['messages'] if isinstance(m.get('content'), str)
                        and m['content'].startswith('[Model-directed execution]'))
            assert json.loads(wire.splitlines()[-1])['current_request']['input_facts']['host_bounds']['action_limit'] is None
        if propose and len(seen) == 1:
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='check', name=name, arguments_delta=json.dumps(args))])
        else:
            yield StreamChunk(attempt_context=attempt, content='仅展示核对结果。', finish_reason='stop')

    async def run(batch, *unused, **kwargs):
        raw, = batch
        assert raw['name'] == name and json.loads(raw['arguments']) == args
        check = window.input_guard(r)
        check()
        calls.append(name)
        if preview:
            assert tools.ToolPolicy(registry).decide(name, p.execution_context, args).outcome == 'allow'
            reply = '两个同名候选，尚未选中'
        else:
            outcome = await service.execute(tools.ToolCall(raw['id'], name, args),
                                             replace(p.execution_context, check_input=check))
            assert outcome.decision.outcome == 'allow'
            reply = str(effects[-1])
        return [(raw, reply, False, reply)]

    p.adapter.stream_chat = model
    h._execute_tool_calls.side_effect = run
    await engine.execute_chat(handler=h, request=q, runtime=r)
    classify.assert_not_awaited()
    assert seen[0] == list(texts[-1:] if path == 'first' else texts)
    if point:
        assert not calls and not effects
        assert seen[-1].count('这次撤回') == 1
        return
    assert calls == ([name] if propose else [])
    assert effects == ([60] if propose and not preview else [])


@pytest.mark.asyncio
async def test_failed_refresh_does_not_acknowledge():
    r, p, _, q = setup()
    capture(r, change(r, '新消息'))
    before = copy.deepcopy(p.messages)
    r._content_delivery_request = replace(q, user_id=str(uuid4()))
    with pytest.raises(TaskError):
        await engine._inject_runtime_steers(r, p)
    assert p.messages == before and r._steer_messages == ['新消息']
    assert not r.task_user_changes.items[0].delivered
    r._content_delivery_request = q
    await engine._inject_runtime_steers(r, p)
    assert p.messages[-1]['content'] == '新消息'


def test_new_turn_directive_uses_anchor_and_order():
    from services.task_execution.followup import payload, FollowupObservation
    from tests.test_task_execution_reducer import state, plan
    r, _, _, q = setup('继续核对')
    old = plan(state(image_binding_version=3))
    boot = r.task_bootstrap.checkpoint()
    fields = ('conversation_id', 'actor_user_id', 'execution_identity', 'org_id', 'branch_id')
    old = old.model_validate({**old.model_dump(), **{k: boot['input'].get(k) for k in fields}})
    source = dict(checkpoint={'messages': []}, state=old.model_dump(mode='json'),
                  input_message_id=q.context_anchor.input_message_id, message='继续核对')
    current = dict(messages=[dict(role='user', content='继续核对')],
                   _request_context_v1=copy.deepcopy(rr.context(r)), _task_bootstrap=boot)
    def adopt():
        return payload(source, current, task_id=r.task_id, turn_id=uuid4(), model_round=1,
            usage={}, observation=FollowupObservation(relation='continue', evidence=['继续核对']))
    cp = adopt()
    first, second = (change(r, '继续核对', delivered=True) for _ in range(2))
    assert inbox.followup_event(cp, [first, second], r.task_id) == first.event_id
    assert inbox.followup_event(cp, [change(r, '不同'), second], r.task_id) is None
    actor = boot['input']['actor_user_id']
    boot['input']['actor_user_id'] = str(uuid4())
    with pytest.raises(TaskError):
        adopt()
    boot['input']['actor_user_id'] = actor
    current['_request_context_v1']['input_message_id'] = str(uuid4())
    with pytest.raises(TaskError):
        adopt()


def test_host_explain_remains_stricter_than_partial_read():
    r, p, _, q = setup()
    p.initial_request_limit = 'explain'
    rr.freeze(r, q, CURRENT)
    window.bind_limit(r, q, 'partial_read', [])
    assert window.chat_action_limit(r, q, p) == 'explain'


@pytest.mark.parametrize('text', ['补充一下，销售额含税', '确认开始', '引用原文“确认开始”'])
@pytest.mark.parametrize('grade', ['explain', 'partial_read'])
def test_independent_turn_does_not_inherit_classifier(text, grade):
    r, _, _, q = setup('等我确认再分析')
    r.checkpoint_base[rr.KEY]={}
    r.checkpoint_base[rr.KEY]['action_limit'] = dict(stage=grade, source=q.context_anchor.input_message_id)
    row = copy.deepcopy(rr.context(r)['requests'][0])
    row['resolution']=copy.deepcopy(r.checkpoint_base[rr.KEY])
    new, p, _, request = setup(text)
    new.conversation_id = r.conversation_id
    new.task_bootstrap = replace(new.task_bootstrap, actor_user_id=r.task_bootstrap.actor_user_id,
        execution_identity=r.task_bootstrap.execution_identity, conversation_id=r.task_bootstrap.conversation_id)
    request = replace(request, user_id=q.user_id, conversation_id=q.conversation_id)
    new._content_delivery_request = request
    rr.context(new)['requests'].append(row)
    assert 'resolution' not in rr.native_context(new)['recent_requests'][-1]
    assert window.action_limit(new,request) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('host', [None, 'read', 'explain'])
async def test_host_and_legacy_after_append(host):
    r, p, _, q = setup('只看列名')
    p.initial_request_limit = host
    r.checkpoint_base[rr.KEY]={'action_limit':{'stage':'partial_read'}}
    p.execution_context = replace(p.execution_context, action_limit=window.chat_action_limit(r, q, p))
    capture(r, change(r, SUMMARY))
    await engine._inject_runtime_steers(r, p)
    assert r.chat_input_facts['host_bounds']['action_limit'] == host
    assert window.chat_action_limit(r, q, p) == host
    r.checkpoint_base[rr.KEY]['action_limit'] = dict(stage='partial_read', source='damaged')
    assert window.chat_action_limit(r, q, p) == host


@pytest.mark.asyncio
@pytest.mark.parametrize('initial', ['image', 'ambiguous', 'current'])
async def test_reselect_after_delivery(initial):
    r, p, _, q = setup('先核对第一张')
    row = rr.context(r)['requests'][0]
    row['images'] = [dict(reference=dict(message_id=row['message_id'], content_index=i)) for i in (1, 2)]
    guard = window.input_guard(r)
    capture(r, change(r, '改成只核对第二张图，先不生成' if initial != 'current' else '只看D2'))
    await engine._inject_runtime_steers(r, p)
    with pytest.raises(TaskError):
        window.input_guard(r)()
    r.task_direct_seen = tuple(str(i.event_id) for i in r.task_user_changes.items)
    with pytest.raises(TaskError):
        guard()
    window.input_guard(r)()
    assert rr.KEY not in r.checkpoint_base


def test_file_search_contract():
    from services.tools import build_legacy_catalog
    schema = build_legacy_catalog().require('file_search').to_schema()['function']['parameters']
    from services.tools.model_contracts import model_argument_error
    assert not model_argument_error('file_search', {'keyword': '销售'}, schema)
    assert model_argument_error('file_search', {'query': '销售'}, schema)


@pytest.mark.asyncio
@pytest.mark.parametrize('ambiguous', [False, True])
async def test_after_tool_change_picture(monkeypatch, ambiguous):
    from core.config import get_settings
    from schemas.media_parts import ImagePart
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution.image_reference_catalog import for_runtime
    from tests.tool_runtime_support import sampled_attempt
    r, p, h, q, row = fresh_host('核对第一张图')
    q = replace(q, content=[*q.content, *(ImagePart(url=f'https://invalid/{i}.png',
        workspace_path=f'images/{i}.png') for i in (1, 2))])
    row['images'] = [dict(name=f'{i}.png', reference=dict(message_id=row['message_id'], content_index=i))
                     for i in (1, 2)]
    settings = get_settings().model_copy(update=dict(skill_runtime_enabled=False, skill_catalog_enabled=False,
        skill_recommendations_enabled=False, intent_router_enabled=True))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    p.stream_kwargs = {}
    steps = []
    original = r.safe_point
    from unittest.mock import Mock
    native=Mock()
    native.resolve.return_value=[dict(type='image', url='https://invalid/view.png')]
    native.preview.return_value='https://invalid/view.png'
    monkeypatch.setattr('services.task_execution.image_resources.native_resolver', lambda *_:native)
    steer = '改成只核对第二张图，先不生成'
    async def inject(at, **kwargs):
        if at == SafePoint.AFTER_TOOL and len(steps) == 1 and not r.task_user_changes:
            assert rr.KEY not in r.checkpoint_base
            capture(r, change(r, steer))
        return await original(at, **kwargs)
    monkeypatch.setattr(r, 'safe_point', inject)

    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        if len(steps) == 2:
            yield StreamChunk(attempt_context=attempt, content='只核对第二张。', finish_reason='stop')
            return
        if steps:
            assert any(m.get('content') == steer for m in kw['messages'])
        assert rr.SELECT not in {d['function']['name'] for d in kw['tools']}
        ref=for_runtime(r).encode(row['images'][len(steps)]['reference'])
        name,args=('find_available_tools',dict(query='read_conversation_text')) if ambiguous and not steps else ('read_conversation_text',dict(view_image=ref))
        steps.append(args)
        yield StreamChunk(attempt_context=attempt,finish_reason='tool_calls',tool_calls=[
            ToolCallDelta(index=0,id=str(len(steps)),name=name,arguments_delta=json.dumps(args))])

    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert len(steps)==2 and rr.KEY not in r.checkpoint_base
    assert p.ecom_workflow is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('host', [None, 'read'])
@pytest.mark.parametrize('grade', ['partial_read', 'explain'])
async def test_host_projection_across_selection(monkeypatch, host, grade):
    from core.config import get_settings
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    r, p, h, q = setup('核对当前这条')
    r.checkpoint_base[rr.KEY]={}
    r.checkpoint_base[rr.KEY]['action_limit'] = dict(stage=grade, source=q.context_anchor.input_message_id)
    p.execution_context = replace(p.execution_context, action_limit=host)
    settings = get_settings().model_copy(update=dict(skill_runtime_enabled=False, skill_catalog_enabled=False,
        skill_recommendations_enabled=False, intent_router_enabled=True))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    p.stream_kwargs = {}
    observed = []

    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        wire = next(m['content'] for m in kw['messages'] if isinstance(m.get('content'), str)
                    and m['content'].startswith('[Model-directed execution]'))
        current = json.loads(wire.splitlines()[-1])['current_request']
        observed.append((current['input_facts']['host_bounds']['action_limit'],
                         current.get('execution_boundary'), p.execution_context.action_limit))
        if len(observed) == 1:
            assert rr.SELECT not in {d['function']['name'] for d in kw['tools']}
            yield StreamChunk(attempt_context=attempt,finish_reason='tool_calls',tool_calls=[
                ToolCallDelta(index=0,id='find',name='find_available_tools',arguments_delta=json.dumps(dict(query='file_search')))])
        else:
            yield StreamChunk(attempt_context=attempt, content='核对完毕。', finish_reason='stop')

    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert observed == [(host, None, host)] * 2
    assert rr.binding(r) is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('external', [False, True, None])
async def test_fixed_calls_after_append(legacy, external):
    from services.tools import ToolExecutionService, ToolRegistry, ToolDispatcher, ToolCall
    from tests.test_chat_input_facts import isolated_tools
    r, p, _, q = setup('先看列名')
    r.checkpoint_base[rr.KEY]={}
    if legacy:
        r.checkpoint_base[rr.KEY]['action_limit'] = dict(stage='partial_read', source=q.context_anchor.input_message_id)
    capture(r, change(r, SUMMARY))
    await engine._inject_runtime_steers(r, p)
    r.task_direct_seen = tuple(str(i.event_id) for i in r.task_user_changes.items)
    specs, handlers, calls = isolated_tools('sum_values')
    service = ToolExecutionService(ToolRegistry(specs), ToolDispatcher(handlers))
    ctx = replace(p.execution_context, check_input=window.input_guard(r),
        action_limit=window.chat_action_limit(r, q, p), authorization_snapshot={'permissions': {
            'fixture.calculate': external is not None, 'fixture.publish': bool(external), 'fixture.network': bool(external)}})
    for spec in specs:
        outcome = await service.execute(ToolCall(spec.name, spec.name, {'numbers': [10, 20, 30]}), ctx)
        assert (outcome.decision.outcome == 'allow') == (external is not None and (external or spec.name == 'sum_values'))
    assert calls == ([60, 'published', 'network'] if external else [] if external is None else [60])


@pytest.mark.parametrize('legacy', ['read', 'partial_read', 'explain', {}, [], 'broken', {'stage': None}])
@pytest.mark.parametrize('host', [None, 'read'])
def test_classification_is_not_a_control(legacy, host):
    r, p, _, q = setup()
    p.initial_request_limit = host
    r.checkpoint_base[rr.KEY]={'action_limit':legacy}
    assert window.chat_action_limit(r,q,p)==host and not rr.binding(r)


@pytest.mark.asyncio
@pytest.mark.parametrize('selection', ['none', 'ambiguous', 'image', 'history'])
@pytest.mark.parametrize('follow', [False, True])
@pytest.mark.parametrize('missing', [False, True])
async def test_unrelated_selection_new_document(monkeypatch, selection, follow, missing):
    from tests.test_chat_input_facts import run_fresh_steps, without_planner
    from services.task_execution import content_objects as co
    from schemas.media_parts import ImagePart
    r, p, h, q, row = fresh_host('登记独立新稿')
    if selection == 'history':
        q.context_anchor.base_revision = 2
        rr.context(r)['context_revision'] = 2
        row2 = dict(row, message_id=str(uuid4()), task_id=str(uuid4()), text_excerpt='上条内容')
        row2['images'] = [dict(name='previous.png', reference=dict(message_id=row2['message_id'], content_index=1))]
        rr.context(r)['requests'].append(row2)
    if selection == 'image':
        q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
        row['images'] = [dict(name='photo.png', reference=dict(message_id=row['message_id'], content_index=1))]
    if missing:
        without_planner(monkeypatch)
    draft = dict(document=dict(items=[dict(blocks=[dict(text='落日下的江面。')])]), continue_execution=follow)
    assert await run_fresh_steps(monkeypatch, (r, p, h, q, row), [('save_task_text', draft)]) == []
    assert len(co.catalog(r.task_execution_state)) == 1 and not r.task_execution_state.operations


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['locate', 'video', 'wrong', 'expired', 'waiting', 'revoked'])
async def test_registered_source_without_extra_selection(monkeypatch, mode):
    from core.config import get_settings
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import content_objects as co
    from services.tools.model_contracts import offered_argument_error
    from tests.tool_runtime_support import sampled_attempt
    from unittest.mock import Mock
    r, p, h, q, row = fresh_host('保存并执行视频脚本')
    if mode == 'locate':
        previous = dict(row, task_id=str(uuid4()), message_id=str(uuid4()), text_excerpt='原始资料',
                        source_sha256=hashlib.sha256('原始资料'.encode()).hexdigest())
        rr.context(r)['requests'].append(previous)
        original = r.safe_point
        async def add_request(at, **kwargs):
            if at == SafePoint.AFTER_TOOL and len(emitted) == 1 and not r.task_user_changes:
                capture(r, change(r, '再核对上一条资料'))
            return await original(at, **kwargs)
        monkeypatch.setattr(r, 'safe_point', add_request)
    p.tool_context.discovered_tools.add('generate_video')
    p.core_tools.append(tools.build_legacy_catalog().require('generate_video').to_schema())
    settings = get_settings().model_copy(update=dict(skill_runtime_enabled=False, skill_catalog_enabled=False,
        skill_recommendations_enabled=False, intent_router_enabled=True))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    compile_input = Mock(wraps=co.compile_input)
    monkeypatch.setattr(co, 'compile_input', compile_input)
    p.stream_kwargs = {}
    emitted = []
    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        offered = {d['function']['name']: d['function'] for d in kw['tools']}
        if not emitted:
            name = co.SAVE
            args = dict(text='一艘小船穿过湖面，镜头拉远。', continue_execution=True)
            if mode == 'waiting':
                args.update(confirmation=dict(tool='generate_video', wait_all=True))
        elif len(emitted) == 1:
            if mode == 'locate':
                name='find_available_tools'
                assert any(m.get('content')=='再核对上一条资料' for m in kw['messages'])
                args=dict(query='read_conversation_text')
            else:
                name = 'generate_video'
                properties = offered[name]['parameters']['properties']['content_source']['properties']
                ref = properties['content_ref']['enum'][0]
                args = dict(content_source=dict(content_ref=ref if mode != 'wrong' else 'doc_unknown',
                    item_index=1, revision=1 if mode != 'expired' else 2))
                if mode in ('video', 'revoked', 'waiting'):
                    assert not offered_argument_error(name, args, offered[name]['parameters'])
                    assert tools.ToolPolicy(tools.build_legacy_catalog()).decide(name, p.execution_context, args).outcome == 'allow'
        else:
            yield StreamChunk(attempt_context=attempt, content='本轮结束。', finish_reason='stop')
            return
        if name == 'generate_video' and mode == 'revoked':
            p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
        assert name in offered
        emitted.append(name)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=str(len(emitted)), name=name, arguments_delta=json.dumps(args))])
    p.adapter.stream_chat = model
    dispatched = []
    async def check_policy(batch, *unused, **kwargs):
        raw, = batch
        native = json.loads(raw['arguments'])
        decision = tools.ToolPolicy(tools.build_legacy_catalog()).decide(raw['name'], p.execution_context, native)
        if decision.outcome == 'allow':
            dispatched.append(native['prompt'])
        return [(raw, '隔离核验', decision.outcome != 'allow', '隔离核验')]
    h._execute_tool_calls.side_effect = check_policy
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert len(emitted) == 2
    if mode == 'locate':
        assert rr.KEY not in r.checkpoint_base and not r.task_execution_state.operations and len(co.objects(r.task_execution_state))==1
    elif mode == 'video':
        assert compile_input.call_count == 1
        assert len(dispatched) == 1 and '一艘小船穿过湖面' in dispatched[0]
    else:
        assert not dispatched
        if mode != 'revoked':
            h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('grade', [None, 'read', 'partial_read', 'explain'])
@pytest.mark.parametrize('blocked', [False, True])
async def test_image_route_then_independent_compute(monkeypatch, grade, blocked):
    from tests.test_chat_input_facts import isolate_workflow_db
    from services.tools.resource_access import resource_boundary
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    from core.config import get_settings
    r, p, h, q, row = fresh_host('先核对图片方案')
    isolate_workflow_db(monkeypatch, q)
    monkeypatch.setattr(engine, '_planner_entry', lambda *_: True)
    route = dict(kind='ordinary_image', mode='new', reuse_through_stage=0, intent='other',
        action_limit=grade, image_execution='not_requested',
        request_context=dict(target=CURRENT, focus='current_request'))
    classify = AsyncMock(return_value=route)
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window', classify)
    settings = get_settings().model_copy(update=dict(skill_runtime_enabled=False, skill_catalog_enabled=False,
        skill_recommendations_enabled=False, intent_router_enabled=True))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    p.stream_kwargs = {}
    p.core_tools.append(tools.build_legacy_catalog().require('code_execute').to_schema())
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'sandbox_enabled': True, 'file_workspace_enabled': True}, action_limit='read' if blocked else None,
        resource_access=resource_boundary(p.execution_context).as_dict())
    seen, calls = [], []
    text = '另外计算十加二十加三十'
    args = dict(code='print(10+20+30)', description='求和')
    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        seen.append({d['function']['name'] for d in kw['tools']})
        if len(seen) == 1:
            capture(r, change(r, text))
        elif len(seen) == 2:
            assert any(m.get('content') == text for m in kw['messages'])
            if 'code_execute' in seen[-1]:
                yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                    ToolCallDelta(index=0, id='calc', name='code_execute', arguments_delta=json.dumps(args))])
                return
        yield StreamChunk(attempt_context=attempt, content='收到。', finish_reason='stop')

    async def dispatch(batch, *a, **kw):
        raw, = batch
        calls.append(json.loads(raw['arguments']))
        return [(raw, '60', False, '60')]
    h._execute_tool_calls.side_effect = dispatch
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert len(seen) >= 2 and calls == ([] if blocked else [args])


@pytest.mark.asyncio
@pytest.mark.parametrize('report', [False, True])
@pytest.mark.parametrize('unavailable', [False, True])
@pytest.mark.parametrize('method', ['file_search', 'code_execute'])
async def test_independent_skill_query(monkeypatch, report, unavailable, method):
    from tests.test_chat_input_facts import isolate_workflow_db, run_fresh_steps
    from tests.test_skill_runtime import Source, item
    from services.tools.resource_access import resource_boundary
    host = fresh_host('独立计算')
    r, p, h, q, _ = host
    p.execution_context = replace(p.execution_context, resource_access=resource_boundary(p.execution_context).as_dict())
    if unavailable:
        isolate_workflow_db(monkeypatch, q)
        monkeypatch.setattr(engine, '_planner_entry', lambda *_: True)
        monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window',
                            AsyncMock(return_value=dict(kind='unavailable', mode='new', reuse_through_stage=0)))
    steps = []
    source = None
    if report:
        source = Source([item('report', tools=(method,))], body='独立核对数据。')
        steps.append(('activate_skill', dict(skill_id='report')))
    args = dict(keyword='销售') if method == 'file_search' else dict(code='print(10+20+30)', description='求和')
    steps.append((method, args))
    assert await run_fresh_steps(monkeypatch, host, steps, source=source, method=method) == [args]
    if report:
        assert 'report' in r.skill_runtime.active


@pytest.mark.asyncio
@pytest.mark.parametrize('via', ['direct', 'ambiguous', 'event'])
@pytest.mark.parametrize('restore', [True, False])
async def test_switch_back_then_dispatch(via, restore):
    from services.tools import ToolExecutionService, ToolRegistry, ToolDispatcher, ToolCall
    from tests.test_chat_input_facts import isolated_tools
    r, p, _, q = setup('另外计算合计')
    old = dict(rr.context(r)['requests'][0], task_id=str(uuid4()), message_id=str(uuid4()),
               text_excerpt='先核对列名', source_sha256=hashlib.sha256('先核对列名'.encode()).hexdigest())
    source = str(uuid4()) if via == 'event' else old['message_id']
    old['resolution'] = dict(status='resolved', focus='current_request', input_message_id=old['message_id'],
        target=dict(CURRENT, source_message_id=old['message_id'], source_sha256=old['source_sha256']),
        action_limit=dict(stage='partial_read', source=source, actor=q.user_id, thread=q.conversation_id))
    rr.context(r)['requests'].append(old)
    if restore:
        r, p, _, q = await restored(r, p, q)
    specs, handlers, calls = isolated_tools('sum_values')
    service = ToolExecutionService(ToolRegistry(specs), ToolDispatcher(handlers))
    ctx = replace(p.execution_context, action_limit=window.chat_action_limit(r, q, p),
                  check_input=window.input_guard(r), authorization_snapshot={'permissions': {'fixture.calculate': True}})
    await service.execute(ToolCall('sum', 'sum_values', {'numbers': [10, 20, 30]}), ctx)
    assert calls == [60]
    assert old['resolution']['action_limit']['source'] == source

@pytest.mark.parametrize('selected', [False, True])
def test_upload_display_without_planner(selected):
    from services.task_execution import request_resolution as rr
    from services.task_execution.request_window import chat_input
    r, p, h, q, row = fresh_host('展示上传的原图')
    ref = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='photo.png', reference=ref)]
    r.chat_input_facts = chat_input(r, q, p.execution_context)
    assert r.chat_input_facts
    rr.check_display(r,q,ref)
    assert rr.KEY not in r.checkpoint_base

@pytest.mark.asyncio
@pytest.mark.parametrize('selected', [False, True])
async def test_explicit_display_from_prior_message(monkeypatch, selected):
    from services.handlers.chat import content_tools
    from services.task_execution.image_reference_catalog import for_runtime
    from tests.test_chat_input_facts import run_fresh_steps
    from unittest.mock import Mock
    host = fresh_host('展示刚才上传的原图')
    r, p, h, q, row = host
    q.context_anchor.base_revision = 2
    catalog = rr.context(r)
    catalog.update(context_revision=2, image_reference_version=1)
    previous = dict(row, message_id=str(uuid4()), task_id=str(uuid4()), text_excerpt='原图')
    ref = dict(message_id=previous['message_id'], content_index=1)
    previous['images'] = [dict(name='previous.png', reference=ref)]
    catalog['requests'].append(previous)
    show = Mock(return_value=dict(type='image', url='https://test.invalid/original.png',
        image_presentation='existing_image', source_message_id=ref['message_id'], source_content_index=1))
    monkeypatch.setattr(content_tools, 'show_image', show)
    short = for_runtime(r).encode(ref)
    assert 'image_ref' in short
    steps = []
    if selected:
        steps.append(('find_available_tools',dict(query=content_tools.READ)))
    steps.append((content_tools.READ, dict(show_image=short)))
    assert not await run_fresh_steps(monkeypatch, host, steps)
    assert show.call_count == 1, str(p.messages[-4:])[-900:]
    assert show.call_args.args[-1] == ref


@pytest.mark.asyncio
async def test_old_saved_selection_cannot_create_paid_batch():
    from tests.test_saved_image_dispatch import selected_case
    from services.task_execution import saved_image_dispatch
    r, p, h, q, row = await selected_case((2, 4), count=5)
    r.chat_input_facts = {'host_bounds': {}}
    assert not await saved_image_dispatch.prepare(r, q, p)
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_five_drafts_revision_wait_and_explicit_item_proof(monkeypatch):
    from tests.test_chat_input_facts import run_fresh_steps
    from tests.test_content_objects import ref
    from tests.semantic_fixtures import observed_revision
    from tests.test_task_execution_model_bridge import call
    from services.task_execution import content_objects as co, item_confirmation as confirmation
    from schemas.media_parts import ImagePart
    from services.task_execution.image_reference_catalog import for_runtime
    r, p, h, q, row = fresh_host('以商品图为参考做五项，先给我看，等我确认')
    q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
    image = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='photo.png', reference=image)]
    material = dict(reference=for_runtime(r).encode(image), role='原商品', usage='input')
    draft = dict(document=dict(items=[dict(title=f'方案{i}', blocks=[dict(text=f'第{i}项商品方案，保留主体', purpose='input')],
        materials=[material]) for i in range(1, 6)]), confirmation=dict(tool='generate_image', wait_all=True))
    saved = []
    native_save = co.save
    def snapshot(*args, **kwargs):
        result = native_save(*args, **kwargs)
        saved.append(result[0])
        return result
    monkeypatch.setattr(co, 'save', snapshot)
    assert not await run_fresh_steps(monkeypatch, (r, p, h, q, row), [(co.SAVE, draft)])
    assert len(saved) == 1
    # Exercise revision on the native state immediately after registration.
    r.task_execution_state = saved[0]
    rows = co.catalog(r.task_execution_state)
    assert len(rows) == 1, str(p.messages[-3:])[-650:]
    old = rows[0]
    _, before, _ = co.load(r.task_execution_state, ref(old))
    observed_revision(r, q, old)
    from services.tools.catalog import build_capability_catalog
    patch = call(co.SAVE, dict(base=ref(old, 3), updates=[dict(item_index=3,
        item=dict(block_ops=[dict(op='replace', block_id=before.items[2].blocks[0].id, text='第三项只改背景，保留商品', purpose='input')]))]), 'only-third')
    r.task_execution_state, *_ = co.save(r, patch, build_capability_catalog())
    latest, = co.catalog(r.task_execution_state)
    assert latest['revision'] == old['revision'] + 1, str(p.messages[-2:])[-550:]
    _, after, _ = co.load(r.task_execution_state, ref(latest))
    assert [i for i, pair in enumerate(zip(before.items, after.items), 1) if pair[0] != pair[1]] == [3]
    assert not r.task_execution_state.operations
    _verify_confirmation_handoff(r, q, latest)
    event = change(r, '只生成最新版第二和第四项', delivered=True)
    capture(r, event)
    r.task_direct_seen = (str(event.event_id),)
    r._content_delivery_request = q
    window.refresh_chat_input(r, p.execution_context)
    from services.handlers.chat import content_tools
    from services.tools import build_legacy_catalog
    tools = content_tools.model_tools([build_legacy_catalog().require('generate_image').to_schema()],
                                      saved_text_available=True)
    confirmation.offer_proposal(tools, r, q, r.task_execution_state)
    params = tools[0]['function']['parameters']['properties']
    source, = params['confirmation_proposal']['enum']
    assert source == confirmation._proposal_source(r, q)
    from services.tools.model_contracts import offered_argument_error
    example = json.dumps({'confirmation_proposal': source})
    assert example in tools[0]['function']['description']
    for invalid in (True, 'True', 'input_expired'):
        error = offered_argument_error('generate_image', dict(confirmation_proposal=invalid),
                                       tools[0]['function']['parameters'], public=True)
        assert example in json.loads(error)['message']
    candidate = call('generate_image', dict(content_source=ref(latest, 2), confirmation_proposal=source), 'suggest')
    gate = confirmation.check(candidate, r.task_execution_state, '', semantic=confirmation.directive(q, r))
    assert confirmation.check_proposal(r, q, candidate, gate) is None
    # A waiting draft saved under this very input cannot confirm itself.
    from services.task_execution.reducer import digest as input_digest
    state = r.task_execution_state
    same_input = tuple(b.model_copy(update={'input_sha256':input_digest(sorted(r.task_direct_seen))})
                       for b in state.call_bindings)
    r.task_execution_state = state.model_copy(update={'call_bindings':same_input})
    assert confirmation.check_proposal(r, q, candidate, gate)[0] == 'CONTENT_CONFIRMATION_PROPOSAL_INVALID'
    r.task_execution_state = state
    stale = call('generate_image', dict(content_source=ref(old, 2), confirmation_proposal=source), 'stale')
    assert confirmation.check_proposal(r, q, stale, gate)[0] == 'CONTENT_BASE_VERSION_CHANGED'
    assert not r.checkpoint_base['_media_decisions_v1']['items']
    assert not r.task_execution_state.operations
    assert not confirmation.directive(q, r).approved
    for index in (2, 4):
        proposal = call('generate_image', dict(content_source=ref(latest, index)), f'item-{index}')
        check = lambda proof: confirmation.check(proposal, r.task_execution_state, '', semantic=proof)
        assert check(confirmation.directive(q, r))[0] == 'CHAT_MEDIA_AWAITING_USER'
        proof = confirmation.MediaDirective(tool='generate_image', approved=[2, 4],
            artifact_id=latest['artifact_id'], revision=latest['revision'])
        assert check(proof) is None
        assert check(proof.model_copy(update={'revision': old['revision']}))
        assert check(proof.model_copy(update={'approved': [3]}))
    fourth = call('generate_image', dict(content_source=ref(latest, 4), confirmation_proposal=source), 'fourth')
    wrong = call('generate_image', dict(content_source={**ref(latest, 2), 'revision':old['revision']},
                                        confirmation_proposal=source), 'wrong')
    assert confirmation.check_proposal(r, q, wrong, gate)[0] == 'CONTENT_BASE_VERSION_CHANGED'
    duplicate = dict(candidate, id='duplicate')
    errors = {'suggest':gate, 'duplicate':gate}
    confirmation.resolve_proposals(r, q, [candidate, duplicate], errors)
    assert len(errors) == 2 and not r.checkpoint_base['_media_decisions_v1']['items']
    from services.handlers.chat import repair_receipts
    prior = call('generate_image', dict(content_source=ref(latest, 2)), 'waiting-2')
    from types import SimpleNamespace as Offer
    for offered, visible in ((tools[0]['function'], True), (None, False),
                             (dict(parameters=dict(properties=dict(content_source={}, confirmation_proposal=dict(
                                 type='string', enum=['input_expired'])))), False)):
        offer = Offer(functions={'generate_image': offered}) if offered else None
        field = confirmation.current_proposal_field(offer, r, q)
        code, notice = confirmation.check(prior, r.task_execution_state, '', semantic=confirmation.directive(q, r),
                                          proposal_field=field)
        assert code == 'CHAT_MEDIA_AWAITING_USER' and (example in notice) == visible
        assert 'input_expired' not in notice
    waiting = repair_receipts.waiting_slots(r, q, [prior], {'waiting-2': gate})
    assert set(waiting) == {'waiting-2'}
    gates = {'suggest': gate, 'fourth': gate}
    cleaned = confirmation.resolve_proposals(r, q, [candidate, fourth], gates)
    assert not gates and all('confirmation_proposal' not in c['arguments'] for c in cleaned)
    conflicting = {'suggest':gate}
    confirmation.resolve_proposals(r, q, [candidate], conflicting)
    assert conflicting['suggest'][0] == 'CONTENT_CONFIRMATION_DECISION_CHANGED'
    decision = proof.model_copy(update={'confirmation_only': True})
    checkpoint = json.loads(json.dumps({**r.checkpoint_base,
        '_task_user_changes': r.task_user_changes.model_dump(mode='json'),
        '_task_direct_seen': list(r.task_direct_seen)}))
    r.task_user_changes = inbox.restore(checkpoint, root_task_id=r.task_id, owner_task_id=r.task_id)
    r.checkpoint_base = checkpoint
    confirmation.record_decision(r, q, r.task_execution_state, decision)
    entry, = checkpoint['_media_decisions_v1']['items']
    assert entry['event_id'] == str(event.event_id) and entry['message_sha256'] == event.message_sha256
    assert entry['revision'] == latest['revision'] and entry['approved_items'] == [2, 4]
    assert entry['artifact_id'] == latest['artifact_id'] and entry['object_key'] == latest['object_key']
    with pytest.raises(TaskError, match='CONTENT_CONFIRMATION_DECISION_CHANGED'):
        confirmation.record_decision(r, q, r.task_execution_state, decision.model_copy(update={'approved': [1]}))
    assert not confirmation.directive(q, r).approved
    assert confirmation._proposal_source(r, q) == source
    await _exercise_approved_slots(r, p, q, latest, decision, h, monkeypatch, waiting)
    capture(r, change(r, '先不生成'))
    assert confirmation.check_proposal(r, q, candidate, gate)[0] == 'CONTENT_CONFIRMATION_PROPOSAL_INVALID'
    r.consume_steer_messages()
    window.refresh_chat_input(r, p.execution_context)
    assert confirmation._proposal_source(r, q) != source
    assert confirmation.check_proposal(r, q, candidate, gate)[0] == 'CONTENT_CONFIRMATION_PROPOSAL_INVALID'
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('next_step', ['retry', 'select', 'save', 'accept', 'select_accept'])
@pytest.mark.parametrize('initial_select', [False, True])
async def test_ordinary_image_failure_then_new_input(monkeypatch, next_step, initial_select):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import image_resources, content_objects as co
    from services.tools import build_legacy_catalog
    from tests.tool_runtime_support import sampled_attempt
    from core.config import get_settings
    from schemas.media_parts import ImagePart
    from unittest.mock import Mock
    from services.task_execution.image_reference_catalog import for_runtime
    r, p, h, q, row = fresh_host('用本轮图片做一张海报')
    q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
    ref = dict(message_id=row['message_id'], content_index=1)
    row['images'] = [dict(name='photo.png', reference=ref)]
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=True, intent_router_enabled=True,
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    classify = AsyncMock(side_effect=AssertionError('ordinary call entered planner'))
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window', classify)
    resolver = Mock(side_effect=PermissionError('isolated'))
    monkeypatch.setattr(image_resources, 'native_resolver', resolver)
    p.stream_kwargs = {}
    p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'chat_image_async_enabled': True})
    steer = '独立保存文案并继续' if next_step == 'save' else '重新用这张图做海报'
    original = r.safe_point
    async def inject(at, **kw):
        if at == SafePoint.AFTER_TOOL and resolver.called and not r.task_user_changes:
            assert resolver.call_count == 1
            if next_step.endswith('accept'):
                from tests.test_chat_input_facts import install_image_acceptance
                install_image_acceptance(monkeypatch, r, h)
                r.task_image_resource_resolver = image_resources.create_resolver(h, q, p.execution_context)
                resolver.side_effect = None
                resolver.return_value.known_sources.return_value = []
            capture(r, change(r, steer))
        return await original(at, **kw)
    monkeypatch.setattr(r, 'safe_point', inject)
    steps = (['find_available_tools'] if initial_select else []) + ['generate_image'] + (['find_available_tools'] if next_step.startswith('select') else []) + [
        co.SAVE if next_step == 'save' else 'generate_image']
    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        if not steps:
            yield StreamChunk(attempt_context=attempt, content='结束', finish_reason='stop')
            return
        if resolver.called:
            assert any(m.get('content') == steer for m in kw['messages'])
        name = steps.pop(0)
        assert name in {t['function']['name'] for t in kw['tools']}
        short = for_runtime(r).encode(ref)
        if name == co.SAVE:
            args = dict(document=dict(items=[dict(blocks=[dict(text='另存一段文案')])]), continue_execution=True)
        elif name=='find_available_tools': args=dict(query='generate_image')
        else:
            args = dict(draft=dict(title='海报', body='保留产品，背景改成湖景。',
                materials=[dict(reference=short, role='产品底图', usage='input')]))
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=f'call-{len(steps)}', name=name, arguments_delta=json.dumps(args))])
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert not steps and resolver.call_count == (1 if next_step == 'save' or next_step.endswith('accept') else 2), str(p.messages[-2:])[:500]
    assert len(co.catalog(r.task_execution_state)) == int(next_step == 'save' or next_step.endswith('accept'))
    assert rr.KEY not in r.checkpoint_base
    classify.assert_not_awaited()
    if next_step.endswith('accept'):
        assert r.task_image_resource_resolver.prepare_request.await_count == 1
        assert h._execute_tool_calls.await_count == 1
        operation, = r.task_execution_state.operations
        assert operation.status == 'accepted'
    else:
        h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['ready', 'waiting', 'file', 'independent', 'independent_pick', 'independent_amb', 'independent_current', 'independent_request', 'wrong_source', 'revoked', 'no_proposal', 'pair', 'pair_declined', 'pair_stale', 'pair_wrong_version', 'revoke_waiting', 'refuse', 'quote'])
async def test_explicit_saved_image_offer(monkeypatch, mode):
    await _explicit_saved_image_offer(monkeypatch, mode)


async def _explicit_saved_image_offer(monkeypatch, mode):
    review = AsyncMock(return_value=mode != 'pair_declined')
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', review)
    from core.config import get_settings
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import content_objects as co
    from services.tools import build_legacy_catalog
    from services.tools.model_contracts import offered_argument_error
    from tests.tool_runtime_support import sampled_attempt
    from tests.test_chat_input_facts import install_image_acceptance
    r, p, h, q, _ = fresh_host('先保存五项，再处理第二项')
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=True,
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    p.stream_kwargs = {}
    p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'chat_image_async_enabled': True})
    install_image_acceptance(monkeypatch, r, h)
    if mode == 'file':
        from services.task_execution import steer_attachments
        monkeypatch.setattr(steer_attachments, 'project', lambda *a, **kw: ('已核验附件', []))
    pick = mode.startswith('independent_')
    selection = mode.removeprefix('independent_')
    if pick:
        mode='independent'
    waiting = mode not in ('ready', 'revoked')
    message = '只生成第二和第四项' if mode.startswith('pair') else '我确认生成第二项'
    message = {'independent':'另画一张火箭发射图，之前的稿件继续等待', 'refuse':'不要生成，先等我通知', 'quote':'“生成第二项”是示例，请解释这句话'}.get(mode, message)
    emitted = []
    original = r.safe_point
    async def inject(at, **kwargs):
        if waiting and at == SafePoint.AFTER_TOOL and len(emitted) == 1 and not r.task_user_changes:
            capture(r, change(r, message, attached=mode == 'file'))
        return await original(at, **kwargs)
    monkeypatch.setattr(r, 'safe_point', inject)

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        offered = {t['function']['name']: t['function']['parameters'] for t in kwargs['tools']}
        if not emitted:
            name = co.SAVE
            args = dict(document=dict(items=[dict(title=f'景色{i}', blocks=[
                dict(text=f'湖景壁纸第{i}项，远山与夕阳。', purpose='input')]) for i in range(1, 6)]),
                continue_execution=True)
            if waiting:
                args.update(confirmation=dict(tool='generate_image', wait_all=True))
        elif len(emitted)==1 and pick:
            name='find_available_tools'
            args=dict(query={'pick':'generate_image','amb':'file_search','request':'read_conversation_text','current':'save_task_text'}[selection])
        elif len(emitted) == 1+int(pick) and mode == 'independent':
            name = 'generate_image'
            args = dict(draft=dict(title='火箭', body='一枚火箭从海岸发射台升空，夜空中有云。', materials=[]))
        elif len(emitted) == 1:
            if mode in ('refuse', 'quote'):
                assert any(message in str(m.get('content')) for m in kwargs['messages'])
                emitted.append('answer')
                yield StreamChunk(attempt_context=attempt, finish_reason='stop', content='没有发起生成。')
                return
            name = 'generate_image'
            props = offered[name]['properties']
            assert ('confirmation_proposal' in props) == waiting
            ref = props['content_source']['properties']['content_ref']['enum'][0]
            saved = co.catalog(r.task_execution_state)[0]
            _, _, item = co.load(r.task_execution_state, dict(artifact_id=saved['artifact_id'], item_index=2))
            args = dict(content_source=dict(content_ref=ref, revision=1, item_index=2, block_ids=[item.blocks[0].id]))
            if waiting:
                assert any(message in str(m.get('content')) for m in kwargs['messages'])
                args['confirmation_proposal'] = props['confirmation_proposal']['enum'][0]
                if mode == 'no_proposal':
                    args.pop('confirmation_proposal')
                if mode == 'wrong_source':
                    args['confirmation_proposal'] = 'input_expired'
            if mode in ('revoked', 'revoke_waiting'):
                p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
        else:
            yield StreamChunk(attempt_context=attempt, finish_reason='stop', content='结束')
            return
        if mode != 'wrong_source':
            error = offered_argument_error(name, args, offered[name])
            assert not error, error
        emitted.append(name)
        batch = [ToolCallDelta(index=0, id=str(len(emitted)), name=name, arguments_delta=json.dumps(args))]
        if mode.startswith('pair') and name == 'generate_image':
            _, _, fourth = co.load(r.task_execution_state, dict(artifact_id=saved['artifact_id'], item_index=4))
            args['content_source'].update(item_index=4, block_ids=[fourth.blocks[0].id])
            assert not offered_argument_error(name, args, offered[name])
            if mode == 'pair_stale':
                args['confirmation_proposal'] = 'input_expired'
            elif mode == 'pair_wrong_version':
                args['content_source']['revision'] = saved['revision'] + 1
            batch.append(ToolCallDelta(index=1, id='4', name=name, arguments_delta=json.dumps(args)))
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=batch)
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert emitted==[co.SAVE,*(['find_available_tools'] if pick else []),'answer' if mode in ('refuse','quote') else 'generate_image']
    ledger = r.checkpoint_base['_media_decisions_v1']['items']
    if mode == 'pair_declined':
        review.assert_awaited_once()
        assert not r.task_execution_state.operations
        assert [entry['proposed_items'] for entry in ledger] == [[2, 4]]
        assert 'approved_items' not in ledger[0]
        assert all(not call.args[0] for call in h._execute_tool_calls.await_args_list)
    elif mode == 'independent':
        assert rr.KEY not in r.checkpoint_base
        h._execute_tool_calls.assert_awaited_once()
        assert not ledger and len(r.task_execution_state.operations) == 1
        assert sum(bool(i.get('awaiting_confirmation')) for row in co.catalog(
            r.task_execution_state, for_model=True) for i in row['items']) == 5
    elif mode in ('waiting', 'file', 'pair', 'ready'):
        expected = [2, 4] if mode == 'pair' else [2]
        assert h._execute_tool_calls.await_count == 1
        assert len(r.task_execution_state.operations) == len(expected), str(p.messages[-3:])[:900]
        assert all(op.status == 'accepted' for op in r.task_execution_state.operations)
        assert review.await_count == int(waiting)
        assert [entry['approved_items'] for entry in ledger] == ([expected] if waiting else [])
    else:
        assert not r.task_execution_state.operations
        if mode.startswith('pair_'):
            h._execute_tool_calls.assert_not_awaited()
            assert not ledger
        # An unavailable tool cannot promote a model proposal into user approval.
        assert not any('approved_items' in entry for entry in ledger)
        assert [entry['proposed_items'] for entry in ledger] == ([[2]] if mode == 'revoke_waiting' else [])
        h._execute_tool_calls.assert_not_awaited()
    return r


async def _exercise_approved_slots(r, p, q, latest, decision, h, monkeypatch, waiting):

    from types import SimpleNamespace
    from uuid import UUID
    from tests.test_content_objects import ref
    from tests.test_task_execution_model_bridge import call
    from tests.test_task_execution_image_operations import Store
    from services.task_execution import content_objects as co, item_confirmation, direct_loop
    from services.task_execution.image_operations import prepare_image_operations
    from services.task_execution.image_continuation import advance_images
    from services.task_execution.contracts import TaskState
    from services.agent.agent_result import AgentResult
    from services.tools import ToolCall, ToolDispatcher, ToolExecutionService
    from services.task_execution.reducer import digest
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags, "chat_image_async_enabled": True})
    batch = []
    slots = {}
    for i in (2, 4):
        reference = ref(latest, i)
        raw = call('generate_image', dict(content_source=reference), f'image-{i}')
        assert item_confirmation.check(raw, r.task_execution_state, '', semantic=decision) is None
        compiled, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, reference)
        assert f'第{i}项' in compiled['prompt']
        slots[raw['id']] = item_confirmation.slot(r.task_execution_state, 'generate_image', reference)
        item_confirmation.record_slot(r, r.task_execution_state, raw, reference, compiled=compiled)
        batch.append(call('generate_image', compiled, raw['id']))
    class SavedStore(Store):
        async def begin(self, state, *, call, **kwargs):
            from services.tools.spec import thaw
            payload = SimpleNamespace(name=call.name, call_id=call.call_id, arguments=thaw(call.arguments))
            return await super().begin(state, call=payload, **kwargs)

    store = SavedStore(r.task_execution_state, UUID(r.turn_id))
    r.task_operation_store = store
    r.task_execution_state, errors = direct_loop.stage_native_calls(r, p, batch, store.registry, media_slots=slots)
    assert not errors
    prepare = AsyncMock(side_effect=lambda args, *_a, **_kw: (args, [dict(content_index=1,content_sha256='a'*64)], None))
    r.task_image_resource_resolver = SimpleNamespace(prepare_request=prepare)
    r.task_execution_state, errors = await direct_loop.bind_image_recipes(r, batch, store.registry)
    assert not errors and prepare.await_count == 2
    coordinator, errors = prepare_image_operations(r, batch, store.registry)
    assert not errors
    handler = SimpleNamespace(_actor_enabled=True, _actor_invocation_store=object(),
        _actor_turn_id=r.turn_id, _actor_execution_token=str(uuid4()))
    from services.task_execution import image_batch
    approval = AsyncMock(return_value=True)
    monkeypatch.setattr(image_batch, 'request_confirmation', approval)
    await image_batch.confirm(handler, q, r, batch, coordinator, set(slots), None)
    approval.assert_awaited_once()
    io = AsyncMock(side_effect=[AgentResult('隔离受理', metadata=dict(accepted=True, completed=False,
        task_id=str(uuid4()), message_id=str(uuid4()), submission_state='queued')) for _ in batch])
    service = ToolExecutionService(store.registry, ToolDispatcher({('legacy', 'generate_image'): io}))
    context = p.execution_context
    results = []
    for raw in batch:
        tool = ToolCall(raw['id'], raw['name'], json.loads(raw['arguments']))
        lifecycle = coordinator.lifecycle(handler, context, raw['id'])
        result = await service.execute(tool, context, before_dispatch=lifecycle.begin, on_result=lifecycle.complete)
        assert result.metadata['accepted']
        results.append((raw, result, False, '已受理'))
    _check_repair_projection(r, q, results, waiting)
    assert io.await_count == 2 and len(r.task_execution_state.operations) == 2
    op = next(o for o in r.task_execution_state.operations if o.invocation_id == 'image-2')
    child_id = op.receipt_ref.split(':')[1]
    part = dict(type='image', url='https://invalid/second.png')
    child = dict(operation_id=op.id, child_task_id=child_id, user_id=q.user_id,
        org_id=None, conversation_id=q.conversation_id, status='completed', phase='published',
        message_status='completed', generation_task_id=child_id, message_id=str(uuid4()), message_revision=1,
        part=part, message_content=[part], part_sha256=digest(part),
        origin=dict(parent_task_id=r.task_id, tool_call_id=op.invocation_id, turn_id=r.turn_id))
    state, sources, failures = advance_images(r.task_execution_state, [child], owner_task_id=r.task_id, base_revision=1)
    assert not failures and len(sources) == 1
    from tests.test_chat_input_facts import isolated_tools
    from services.tools import ToolRegistry
    capture(r, change(r, '另外汇总本地表格', delivered=True))
    r.task_direct_seen = tuple(str(event.event_id) for event in r.task_user_changes.items)
    window.refresh_chat_input(r, context)
    specs, handlers, sums = isolated_tools('sum_values')
    calc = ToolExecutionService(ToolRegistry(specs), ToolDispatcher(handlers))
    ctx = replace(context, check_input=window.input_guard(r),
                  authorization_snapshot={'permissions': {'fixture.calculate': True}})
    await calc.execute(ToolCall('table', 'sum_values', {'numbers': [10, 20, 30]}), ctx)
    assert sums == [60] and io.await_count == 2
    r.task_execution_state = TaskState.model_validate_json(state.model_dump_json())
    assert {op.invocation_id: op.status for op in state.operations} == {'image-2': 'completed', 'image-4': 'accepted'}
    replay = coordinator.lifecycle(handler, context, 'image-4', recovery_only=True)
    receipt = await replay.replay(tool, context, service.policy.decide(tool.name, context, tool.arguments))
    assert receipt.execution.replayed and io.await_count == 2
    assert store.calls == ['image-2', 'image-4', 'image-4']
    from tests.test_model_directed_loop import execute
    from services.handlers.chat import content_tools
    from unittest.mock import Mock
    source, = sources
    assert source['task_id'] == child_id
    ref = dict(message_id=source['message_id'], content_index=source['content_index'])
    rr.context(r)['image_results'] = [dict(source_message_id=ref['message_id'], content_index=0, task_id=child_id)]
    display = Mock(return_value=dict(**part, source_message_id=ref['message_id'],
        source_content_index=0, image_presentation='existing_image'))
    monkeypatch.setattr(content_tools, 'show_image', display)
    blocks = await execute(r, p, h, q, [call(content_tools.READ, {'show_image': ref}, 'display-second')])
    assert [b for b in blocks if b['type'] == 'image'] == [display.return_value], str(p.messages[-1])[:300]
    assert display.call_count == 1 and io.await_count == 2 and len(r.task_execution_state.operations) == 2


@pytest.mark.asyncio
async def test_planner_barrier_leaves_unrelated_calls_untouched():
    from tests.test_skill_image_routing import flow
    planner = flow()
    planner.runtime.chat_input_facts = {'message_id': str(uuid4())}
    planner.activated = AsyncMock()
    assert await planner.barrier([{'name': 'file_search'}]) is None
    planner.activated.assert_not_awaited()
    assert await planner.barrier([{'name': 'plan_ecommerce_images'}])
    planner.activated.assert_awaited_once()


def _verify_confirmation_handoff(runtime, request, latest):
    """Simulate the adoption RPC checkpoint, including its synthetic input event."""
    import copy
    from services.task_execution import item_confirmation as confirmation, direct_loop
    from services.task_execution.reducer import digest
    from services.task_execution.content_delivery import KEY
    from tests.test_content_objects import ref
    from tests.test_task_execution_model_bridge import call
    r = copy.copy(runtime)
    r.checkpoint_base = copy.deepcopy(runtime.checkpoint_base)
    state = runtime.task_execution_state
    r.task_execution_state = None
    r._content_delivery_request = request
    r.task_followup_candidate = {'state':state.model_dump(mode='json')}
    token = confirmation._proposal_source(r, request)
    assert token
    calls = [call('generate_image', dict(content_source=ref(latest, i), confirmation_proposal=token),
                  f'followup-{i}') for i in (2, 4)]
    def resolve(batch):
        gates = {c['id']: confirmation.check(c, state, '') for c in batch}
        cleaned = confirmation.resolve_proposals(r, request, batch, gates)
        assert not gates
        return cleaned
    cleaned = resolve(calls)
    assert direct_loop.can_resume_content_calls(r, cleaned, request, source=r.task_followup_candidate)
    assert not r.checkpoint_base['_media_decisions_v1']['items']
    event = change(r, '只生成最新版第二和第四项', delivered=True)
    root = str(state.root_task_id)
    original = copy.deepcopy(r.checkpoint_base)
    original[KEY] = dict(phase='proposed', owner_task_id=str(r.task_id), handoff_root_task_id=root,
                         calls=calls, calls_sha256=digest(calls))
    r.checkpoint_base.update(_task_followup_input_checkpoint=original,
        _task_followup=dict(source_root_task_id=root, input_sha256=event.message_sha256,
                            input_message_id=request.context_anchor.input_message_id))
    r.task_execution_state = state
    capture(r, event)
    from tests.test_request_window_unification import paired_attempt
    from services.task_execution.request_window import input_revision
    paired_attempt(original,calls,owner=r.task_id,root=root,revision=input_revision(r,request),source_sha256='b'*64)
    restored = direct_loop.restored_content_calls(r, {'generate_image'},request)
    assert len(restored) == 2 and confirmation._proposal_source(r, request) == token
    r.task_direct_seen = (str(event.event_id),)
    resolve(restored)
    proof, = r.checkpoint_base['_media_decisions_v1']['items']
    assert 'approved_items' not in proof
    assert proof['proposed_items'] == [2, 4] and proof['event_id'] == str(event.event_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('photo,read_other,discover', [(False, False, False), (False, True, False), (True, False, False), (True, True, True), (True, None, False), (True, None, True)])
@pytest.mark.parametrize('planner', ['on', 'off', 'absent'])
async def test_revision_chain(monkeypatch, photo, read_other, discover, planner):
    await _revision_chat(monkeypatch, photo, read_other, discover, planner)


@pytest.mark.asyncio
async def test_six_images_keep_reference_after_one_edit(monkeypatch):
    await _revision_chat(monkeypatch, True, False, False, 'off', six=True)


async def _revision_chat(monkeypatch, photo, read_other, discover, planner, *, resumed=None, six=False):
    count = 6 if six else 5
    chosen = list(range(1, 7)) if six else [2, 4]
    from core.config import get_settings
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import content_objects as co
    from services.task_execution.image_reference_catalog import for_runtime
    from services.tools import build_legacy_catalog
    from services.tools.model_contracts import offered_argument_error
    from tests.tool_runtime_support import sampled_attempt
    from tests.test_chat_input_facts import install_image_acceptance
    from services.handlers.chat import content_tools
    from schemas.media_parts import ImagePart
    from unittest.mock import Mock
    import sys
    if planner == 'absent':
        for module in ('workflow', 'arguments'):
            monkeypatch.setitem(sys.modules, 'services.agent.image.ecommerce_planner.' + module, None)
    else:
        monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window',
                            AsyncMock(side_effect=AssertionError('ordinary request entered planner')))
    r, p, h, q, row = resumed.host if resumed else fresh_host(f'列{count}项，等我确认' if six else '列五项，等我确认')
    prior_messages = [x.message for x in r.task_user_changes.items] if r.task_user_changes else []
    if photo:
        q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
        ref = dict(message_id=row['message_id'], content_index=1)
        if resumed:
            assert row['images'][0]['reference'] == ref
        else:
            row['images'] = [dict(name='photo.png', reference=ref)]
        display = Mock()
        original_display = content_tools.show_image
        monkeypatch.setattr(content_tools, 'show_image', display)
        def show(*args):
            actual = args[-1]
            return dict(type='image', url='https://invalid/photo.png' if actual == ref else 'https://invalid/second.png',
                        image_presentation='existing_image', source_message_id=actual['message_id'],
                        source_content_index=actual['content_index'])
        display.side_effect = show
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=True, intent_router_enabled=planner == 'on',
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    monkeypatch.setattr(content_tools, 'check_source_scope', lambda *a: None)
    p.stream_kwargs = {}
    p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'chat_image_async_enabled': True, 'ecom_image_planning_enabled': planner == 'on'})
    install_image_acceptance(monkeypatch, r, h)
    review = AsyncMock(return_value=True)
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', review)
    # None isolates display after acceptance, without the revision step.
    full = photo and read_other is True
    if full:
        history = _chain_io(monkeypatch, r, p, h, q, resumed=resumed)
    steps = ['save'] + (['read_other'] if read_other else []) + ['read', 'revise', 'generate']
    if read_other is None:
        steps = ['save', 'inspect', 'generate']
    if photo:
        steps += (['discover'] if discover else []) + ['show']
    events = {'save': '只改第三项的背景', 'revise': '新版六项全部生成' if six else '只生成新版第二和第四项', 'generate': '看原图'}
    if read_other is None:
        events['save'] = '只生成第二和第四项'
    if full:
        steps[steps.index('discover')] = 'compute'
        events.update(generate='先算表格10、20、30之和', compute='展示上传原图')
    if resumed:
        steps.extend(['redo', 'retry'])
        events['show'] = '请按最新版第二项重新生成一张新图'
    expected_messages = [events[step] for step in steps if step in events and step != steps[-1]]
    sent = []
    images = set()
    original = r.safe_point

    async def inject(at, **kwargs):
        for block in (kwargs.get('replay_payload') or {}).get('content_blocks', []):
            if block.get('type') == 'image':
                images.add(block['source_message_id'])
        if resumed and at == SafePoint.AFTER_TOOL and sent and sent[-1] == 'show' and 'show' in events:
            with monkeypatch.context() as isolated:
                isolated.setattr(content_tools, 'show_image', original_display)
                await _show_published(isolated, r, p, h, q, history)
            assert history['io'].await_count == 2
        if at == SafePoint.AFTER_TOOL and sent and sent[-1] in events and steps:
            text = events.pop(sent[-1])
            if resumed:
                resumed.steer(text)
            else:
                capture(r, change(r, text))
        return await original(at, **kwargs)
    monkeypatch.setattr(r, 'safe_point', inject)

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        offered = {t['function']['name']: t['function']['parameters'] for t in kwargs['tools']}
        if not steps:
            yield StreamChunk(attempt_context=attempt, finish_reason='stop', content='结束')
            return
        action = steps.pop(0)
        if action == 'generate' and 'generate_image' not in offered and 'discover' not in sent:
            steps.insert(0, action)
            action = 'discover'
        sent.append(action)
        assert rr.SELECT not in offered and rr.KEY not in r.checkpoint_base
        if full and action == 'show':
            await history['recover']()
        if action in ('show', 'discover'):
            assert len(r.task_execution_state.operations) == len(chosen), str(p.messages[-3:])[:400]
        if action == 'compute':
            name = 'sum_values'
            batch = [dict(numbers=[10, 20, 30])]
        elif action == 'discover':
            name = 'find_available_tools'
            batch = [dict(query='generate_image')]
        elif action == 'inspect':
            name='find_available_tools'
            batch=[dict(query='generate_image')]
        elif action == 'save':
            name = co.SAVE
            batch = [dict(document=dict(items=[dict(title=f'方案{i}', blocks=[dict(text=f'第{i}项山水图', purpose='input')])
                for i in range(1, count + 1)]), confirmation=dict(tool='generate_image', wait_all=True), continue_execution=True)]
            if photo:
                for item in batch[0]['document']['items']:
                    item['materials'] = [dict(reference=for_runtime(r).encode(ref), role='产品图', usage='input')]
        else:
            saved, = co.catalog(r.task_execution_state)
            if action in ('redo', 'retry'):
                assert len(r.task_execution_state.operations) == (2 if action == 'redo' else 3)
                name = 'generate_image'
                props = offered[name]['properties']
                key = props['content_source']['properties']['content_ref']['enum'][0]
                batch = [dict(content_source=dict(content_ref=key, item_index=2,
                    revision=saved['revision'], block_ids=[co.load(r.task_execution_state,
                        dict(artifact_id=saved['artifact_id'],item_index=2))[2].blocks[0].id],
                    regenerate='按第二项重新生成'),
                    confirmation_proposal=props['confirmation_proposal']['enum'][0])]
            elif action in ('discover', 'show'):
                short = for_runtime(r).encode(ref)
                name='find_available_tools' if action=='discover' else content_tools.READ
                batch=[dict(query=content_tools.READ) if action=='discover' else dict(show_image=short)]
            else:
                if action == 'generate':
                    assert saved['revision'] == (1 if read_other is None else 2), str(p.messages[-3:])[:550]
                    assert 'generate_image' in offered, (list(offered), getattr(r, '_content_source_error', None))
                props = offered['generate_image' if action == 'generate' else content_tools.READ]['properties']
                key = props['content_source']['properties']['content_ref']['enum'][0]
                base = dict(content_ref=key, item_index=3, revision=saved['revision'])
                _, doc, item = co.load(r.task_execution_state, dict(artifact_id=saved['artifact_id'], item_index=3))
                if action == 'read_other':
                    name=content_tools.READ
                    batch=[dict(content_source=dict(base,item_index=2))]
                elif action == 'read':
                    name = content_tools.READ
                    batch = [dict(content_source=base)]
                elif action == 'revise':
                    name = co.SAVE
                    batch = [dict(base=base, updates=[dict(item_index=3, block_ops=[dict(op='replace',
                        block_id=item.blocks[0].id, text='第三项背景换成湖景', purpose='input')])], continue_execution=True)]
                else:
                    if read_other is not None:
                        assert [i.blocks[0].text for i in doc.items] == ['第三项背景换成湖景' if i == 3 else f'第{i}项山水图' for i in range(1, count + 1)]
                    if photo:
                        assert all(len(i.materials) == 1 and i.materials[0].reference.message_id == ref['message_id'] for i in doc.items)
                    assert not r.task_execution_state.operations
                    name = 'generate_image'
                    batch = [dict(content_source=dict(base, item_index=i, block_ids=[doc.items[i-1].blocks[0].id]),
                        confirmation_proposal=props['confirmation_proposal']['enum'][0]) for i in chosen]
        for args in batch:
            error = offered_argument_error(name, args, offered[name])
            assert not error, (action, error, args)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=i, id=f'{action}-{i}', name=name, arguments_delta=json.dumps(a)) for i, a in enumerate(batch)])
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert not steps and len(r.task_execution_state.operations) == (3 if resumed else len(chosen)), str(p.messages[-3:])[:500]
    assert [ev.message for ev in r.task_user_changes.items if ev.delivered] == prior_messages + expected_messages
    proof = r.checkpoint_base['_media_decisions_v1']['items'][0]
    assert proof['approved_items'] == chosen and proof['revision'] == (1 if read_other is None else 2)
    if six:
        review.assert_awaited_once()
        assert '共 6 张' in review.await_args.args[3]
        shown = review.await_args.args[4]
        assert len(shown) == 6 and '第三项背景换成湖景' in shown['方案 3']
        assert len({op.invocation_id for op in r.task_execution_state.operations}) == 6
    if photo:
        assert display.call_count == 1, str(p.messages[-3:])[:500]
        assert display.call_args_list[0].args[-1] == ref
        assert images == {ref['message_id']}
        if full:
            monkeypatch.setattr(content_tools, 'show_image', original_display)
            if resumed:
                assert history['io'].await_count == 3
                assert r.task_execution_state.operations[:2] == history['orders']
                return r, p, h, q, row
            await _show_published(monkeypatch, r, p, h, q, history)
            r._test_child = history['child']
            assert r.task_execution_state.operations == history['orders']
            assert history['io'].await_count == 2
            assert history['sums'] == [60]
    return r, p, h, q, row


def _chain_io(monkeypatch, r, p, h, q, *, resumed=None):
    from types import SimpleNamespace
    from uuid import UUID
    from tests.test_task_execution_image_operations import Store
    from services.task_execution.image_operations import prepare_image_operations
    from services.task_execution.image_continuation import advance_images
    from services.task_execution.contracts import TaskState
    from services.agent.agent_result import AgentResult
    from services import tools
    from services.task_execution.reducer import digest
    from tests.test_chat_input_facts import isolated_tools

    class SavedStore(Store):
        async def begin(self, state, *, call, **kwargs):
            from services.tools.spec import thaw
            payload = SimpleNamespace(name=call.name, call_id=call.call_id, arguments=thaw(call.arguments))
            return await super().begin(state, call=payload, **kwargs)

    store = resumed.store if resumed else SavedStore(None, UUID(r.turn_id))
    r.task_operation_store = store
    actor = SimpleNamespace(_actor_enabled=True, _actor_invocation_store=object(),
        _actor_turn_id=r.turn_id, _actor_execution_token=str(uuid4()))
    io = AsyncMock(side_effect=[AgentResult('隔离受理', metadata=dict(accepted=True, completed=False,
        task_id=str(uuid4()), message_id=str(uuid4()), submission_state='queued')) for _ in range(3 if resumed else 2)])
    specs, handlers, sums = isolated_tools('sum_values')
    registry = tools.build_legacy_catalog()
    registry.register(specs[0])
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, registry)
    monkeypatch.setattr('services.permissions.checker.PermissionChecker.check_many',
                        AsyncMock(return_value={'fixture.calculate'}))
    p.execution_context = replace(p.execution_context, authorization_snapshot={'permissions': {'fixture.calculate': True}})
    p.core_tools.append(specs[0].to_schema())
    service = tools.ToolExecutionService(registry, tools.ToolDispatcher({**handlers, ('legacy', 'generate_image'): io}))
    history = dict(io=io, sums=sums)

    async def execute(batch, *args, **kwargs):
        context = replace(p.execution_context, check_input=window.input_guard(r))
        if batch[0]['name'] == 'sum_values':
            raw, = batch
            await service.execute(tools.ToolCall(raw['id'], raw['name'], json.loads(raw['arguments'])), context)
            assert sums == [60]
            return [(raw, '60', False, '60')]
        coordinator = kwargs['task_image_operations']
        assert coordinator and len(batch) in ((1, 2) if resumed else (2,))
        if resumed:
            resumed.check_confirmation([2, 4] if len(batch)==2 else [2])
        results = []
        for raw in batch:
            tool = tools.ToolCall(raw['id'], raw['name'], json.loads(raw['arguments']))
            lifecycle = coordinator.lifecycle(actor, context, raw['id'])
            outcome = await service.execute(tool, context, before_dispatch=lifecycle.begin, on_result=lifecycle.complete)
            assert outcome.metadata['accepted']
            results.append((raw, AgentResult('已受理', metadata=outcome.metadata), False, '已受理'))
        if len(batch) == 1:
            assert io.await_count == 3
            return results
        assert [r.checkpoint_base['_media_decisions_v1']['bindings'][raw['id']]['item_index']
                for raw in batch] == [2, 4]
        op = r.task_execution_state.operations[0]
        child_id = op.receipt_ref.split(':')[1]
        part = dict(type='image', url='https://invalid/second.png')
        child = dict(operation_id=op.id, child_task_id=child_id, user_id=q.user_id,
            org_id=None, conversation_id=q.conversation_id, status='completed', phase='published',
            message_status='completed', generation_task_id=child_id, message_id=str(uuid4()), message_revision=1,
            part=part, message_content=[part], part_sha256=digest(part),
            origin=dict(parent_task_id=r.task_id, tool_call_id=op.invocation_id, turn_id=r.turn_id))
        with pytest.raises(TaskError, match='TASK_CONTINUATION_IMAGE_UNVERIFIED'):
            advance_images(r.task_execution_state, [child], owner_task_id=r.task_id,
                           base_revision=0)
        state, sources, failures = advance_images(r.task_execution_state, [child], owner_task_id=r.task_id, base_revision=1)
        assert not failures and len(sources) == 1
        source, = sources
        history['ref'] = dict(message_id=source['message_id'], content_index=source['content_index'])
        history['child'] = child
        r.task_execution_state = state
        assert [op.status for op in state.operations] == ['completed', 'accepted']
        # Even with the original receipt, a second call in that same input
        # cannot turn the completed item (or its pending sibling) into a new order.
        from services.handlers.chat.content_tools import bind_image_selection
        from services.task_execution import content_objects as co
        row, = co.catalog(state)
        for index in (2, 4):
            with pytest.raises(ValueError, match='CONTENT_IMAGE_REGENERATION_UNCONFIRMED'):
                bind_image_selection(r,q,state,dict(artifact_id=row['artifact_id'],
                    item_index=index, revision=row['revision'], regenerate='重做'))
        snapshot = state.model_dump_json()

        async def recover():
            assert sums == [60]
            restored_state = TaskState.model_validate_json(snapshot)
            assert restored_state.operations == r.task_execution_state.operations
            r.task_execution_state = TaskState.model_validate_json(r.task_execution_state.model_dump_json())
            replay = coordinator.lifecycle(actor, context, tool.call_id, recovery_only=True)
            receipt = await replay.replay(tool, context, service.policy.decide(tool.name, context, tool.arguments))
            assert receipt.execution.replayed and io.await_count == 2
            if not resumed:
                assert store.calls == [batch[0]['id'], batch[1]['id'], batch[1]['id']]
            history['orders'] = restored_state.operations
        history['recover'] = recover
        return results
    h._execute_tool_calls.side_effect = execute
    return history


@pytest.mark.asyncio
@pytest.mark.parametrize('route', [
    'view', 'result', 'bad_sha', 'denied_result', 'preload', 'preload_update', 'video_pick',
    'corrupt_same', 'corrupt_direct', 'corrupt_switch', 'corrupt_reselect',
    'grant_hint', 'compact_selection', 'task_only', 'explicit_base', 'confirm', 'new_draft', 'same_draft', 'video', 'redo',
    'same', 'direct', 'reselect', 'switch', 'pick', 'discover', 'orders',
    'unread', 'conflict', 'bad_root', 'corrupt_pick', 'wrong_user', 'stale', 'switch_restored', 'withdrawn',
])
async def test_adopted_choice(monkeypatch, route):
    compact = route == 'compact_selection'
    hint = route == 'grant_hint' or compact
    if hint:
        route = 'confirm'
    review = AsyncMock(return_value=True)
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', review)
    from services.task_execution import content_objects as co, followup, replay, direct_loop
    from services.handlers.chat import content_tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools.model_contracts import offered_argument_error
    from tests.test_chat_input_facts import run_fresh_steps
    from tests.tool_runtime_support import sampled_attempt

    from types import SimpleNamespace
    corrupt = route.startswith('corrupt_')
    if corrupt:
        route = route.removeprefix('corrupt_')
    result_route = route in ('result','bad_sha','denied_result')
    video = route in ('video','video_pick')
    host = fresh_host('保存五个设计方案')
    if result_route or route in ('orders', 'confirm', 'redo','view'):
        host = await _revision_chat(monkeypatch, True, True if result_route or route == 'redo' else None, result_route or route == 'redo', 'off')
    else:
        items = [dict(title=f'方案{i}', blocks=[dict(text=f'第{i}项原文', purpose='input')]) for i in range(1, 6)]
        await run_fresh_steps(monkeypatch, host, [(co.SAVE, dict(document=dict(items=items)))])
    old, prev, handler, first, origin = host
    state = old.task_execution_state
    assert len(state.operations) == (2 if result_route or route in ('orders','confirm','redo','view') else 0)
    saved, = co.catalog(state)
    text = {'confirm':'开始生成' if hint else '确认生成第一项', 'redo':'按第二项相同方案重新生成一张新图',
            'same_draft':'定位第三项，另存独立方案'}.get(route, '继续改第三项')
    if result_route:
        text = '查看第二项的图片成果'
    r, p, h, q, row = fresh_host(text)
    r.conversation_id = first.conversation_id
    r.task_bootstrap = replace(old.task_bootstrap, task_id=r.task_bootstrap.task_id,
        input_message_id=r.task_bootstrap.input_message_id, original_goal=text)
    q = replace(q, user_id=first.user_id, conversation_id=first.conversation_id)
    q.context_anchor.base_revision = 1
    rr.context(r).update(context_revision=1, requests=[row, origin])
    p.execution_context = replace(prev.execution_context, task_id=r.task_id)
    h.db = handler.db
    p.stream_kwargs = {}
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    from tests.tool_runtime_support import IdentityDB
    h.db = IdentityDB(q.user_id, None)
    if video:
        from services import tools
        p.tool_context.discovered_tools.add('generate_video')
        p.core_tools.append(tools.build_legacy_catalog().require('generate_video').to_schema())
        async def dispatch(batch, *args, **kwargs):
            raw, = batch
            native = json.loads(raw['arguments'])
            assert '第2项原文' in native['prompt']
            assert tools.ToolPolicy(tools.build_legacy_catalog()).decide(raw['name'], p.execution_context, native).outcome == 'allow'
            return [(raw, '隔离核验', False, '隔离核验')]
        h._execute_tool_calls.side_effect = dispatch
    if result_route:
        child = old._test_child
        reader = AsyncMock(return_value=[dict(task_id=child['child_task_id'],message_id=child['message_id'],
            content_index=0,part=child['part'],part_sha256='0'*64 if route == 'bad_sha' else child['part_sha256'])])
        r.task_artifact_reader = SimpleNamespace(reusable_images=reader)
        resolver = AsyncMock(side_effect=PermissionError('isolated') if route == 'denied_result' else None)
        monkeypatch.setattr('services.task_execution.image_resources.create_resolver',lambda *_:resolver)
    if route in ('preload','preload_update'):
        from core.config import get_settings
        settings = get_settings().model_copy(update={'chat_inline_image_enabled':True})
        monkeypatch.setattr('core.config.get_settings',lambda:settings)
        r.read_content_root = AsyncMock(side_effect=PermissionError('isolated'))
        from services.tools import build_legacy_catalog
        p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
        p.execution_context = replace(p.execution_context,
            feature_flags={**p.execution_context.feature_flags,'chat_image_async_enabled':True})
    r.task_followup_candidate = dict(state=state.model_dump(mode='json'), checkpoint=old.checkpoint_base,
        source_sha256=hashlib.sha256(json.dumps(old.checkpoint_base,sort_keys=True,default=str).encode()).hexdigest(),
        input_message_id=row['message_id'], message=text, source_owner_task_id=old.task_id)
    root = state.root_task_id

    async def adopt(source, observation, merged):
        assert observation['relation'] == ('continue' if route == 'confirm' else 'amend')
        event = change(r, text, delivered=True)
        previous = old.task_user_changes.items if old.task_user_changes else ()
        merged['_task_user_changes'] = inbox.UserChanges(root_task_id=root,
            items=(*previous, event)).model_dump(mode='json')
        return dict(outcome='saved', delivery_context=json.loads(json.dumps(merged)))

    r.task_followup_adopt = adopt
    if hint:
        from services.task_execution.chat_grant import envelope, _target
        r.image_selection = envelope(dict(source_message_id=str(uuid4()),items=[1],max_images=1,max_credits=88),
            task_id=r.task_id, input_message_id=row['message_id'], message=text, target=_target(state) if compact else {'revision':saved['revision']})
    steps = {'task_only':['resume'], 'explicit_base':['read','save'], 'confirm':['image']}.get(
        route, ['select','resume'])
    sent = []
    index = 2 if result_route or route in ('video_pick','video','redo','switch', 'pick', 'discover', 'switch_restored', 'conflict') else 3
    correction = f'现在只修改第{index}项的背景'

    if route == 'new_draft':
        correction = '停止修订，另存一份独立文字方案'
    if video:
        correction = '用第二项脚本生成视频'

    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        offered = {t['function']['name']: t['function']['parameters'] for t in kw['tools']}
        if not steps:
            yield StreamChunk(attempt_context=attempt, finish_reason='stop', content='完成')
            return
        action = steps.pop(0)
        sent.append(action)
        assert rr.SELECT not in offered and rr.KEY not in r.checkpoint_base
        if 'initial' in sent[:-1] and route != 'same':
            assert sum(m.get('content') == correction for m in kw['messages']) == 1
        if action == 'view':
            from services.task_execution.image_reference_catalog import for_runtime
            name = content_tools.READ
            args = dict(view_image=for_runtime(r).encode(dict(message_id=origin['message_id'],content_index=1)))
        elif action == 'result':
            image = next(a for a in state.artifacts if a.kind == 'image')
            name, args = 'read_task_result', dict(artifact_id=image.id,expected_revision=r.task_execution_state.revision)
        elif action == 'image':
            name = 'generate_image'
            if name not in offered:
                assert sent.count('image') == 1
                steps.insert(0,'image')
                name, args = 'find_available_tools', dict(query=name)
            elif compact:
                assert set(offered[name]['properties']) == {'action'}
                args = dict(action='execute_authorized_selection')
            else:
                props = offered[name]['properties']
                if hint:
                    assert '仅第1稿，各一张，最多1张，总计不超过88积分' in props['confirmation_proposal']['description']
                n = 2 if result_route or route == 'redo' else 1
                block = co.load(state, dict(artifact_id=saved['artifact_id'],item_index=n))[2].blocks[0]
                ref = props['content_source']['properties']['content_ref']['enum'][0]
                args = dict(content_source=dict(content_ref=ref,item_index=n,revision=saved['revision'],
                    block_ids=[block.id]),confirmation_proposal=props['confirmation_proposal']['enum'][0])
                if route == 'redo':
                    args['content_source']['regenerate'] = text
        elif action == 'new':
            if route in ('preload','preload_update'):
                assert 'draft' in offered['generate_image']['properties']
                assert not any('第3项原文' in str(m) for m in kw['messages'])
            if route in ('new_draft','preload_update'):
                payload = next(json.loads(m['content'].splitlines()[-1])['current_request']
                    for m in reversed(kw['messages']) if str(m.get('content')).startswith('[Model-directed execution]'))
                assert not payload.get('resolution') and not payload['input_facts']['updates'][-1]['processed']
            name, args = co.SAVE, dict(document=dict(items=[dict(title='独立',blocks=[dict(text='独立文稿',purpose='input')])]))
        elif action == 'video':
            name = 'generate_video'
            ref = offered[name]['properties']['content_source']['properties']['content_ref']['enum'][0]
            args = dict(content_source=dict(content_ref=ref,revision=1,item_index=index))
        elif action == 'resume':
            name, args = 'resume_task_execution', dict(relation='amend')
        elif action == 'find':
            name, args = 'find_available_tools', dict(query=co.SAVE)
        else:
            ref = offered[content_tools.READ]['properties']['content_source']['properties']['content_ref']['enum'][0]
            n = 2 if result_route or route == 'redo' else 3 if action in ('select', 'initial') or (route == 'conflict' and action == 'save') else index
            if route == 'unread' and action == 'read':
                n = 2
            base = dict(content_ref=ref, revision=1, item_index=n)
            if action in ('select','pick'):
                name,args=content_tools.READ,dict(content_source=base)
            elif action == 'save':
                name = co.SAVE
                if route == 'stale':
                    base['revision'] = 2
                _, _, item = co.load(state, dict(artifact_id=saved['artifact_id'], item_index=n))
                args = dict(base=base, updates=[dict(item_index=n, block_ops=[dict(op='replace',
                    block_id=item.blocks[0].id, text='改为湖景', purpose='input')])])
                if route == 'discover':
                    result = next(m['content'] for m in reversed(p.messages) if m['role']=='tool')
                    assert 'read_before_revision' not in str(result), str(result)[:300]
            else:
                name, args = content_tools.READ, dict(content_source=base)
        assert name in offered, (action, list(offered), str(kw['messages'][-3:])[:300])
        error = offered_argument_error(name, args, offered[name])
        assert not error, (action, error)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=action, name=name, arguments_delta=json.dumps(args))])
    p.adapter.stream_chat = model
    if route in ('preload','preload_update'):
        steps[:] = ['select','new']
        before = r.safe_point
        async def update(at, **kwargs):
            if route == 'preload_update' and at == SafePoint.AFTER_TOOL and sent and not r.task_user_changes:
                capture(r,change(r,correction))
            return await before(at,**kwargs)
        monkeypatch.setattr(r,'safe_point',update)
        await engine.execute_chat(handler=h,request=q,runtime=r)
        assert rr.KEY not in r.checkpoint_base
        assert len(co.catalog(r.task_execution_state))==1
        assert r.task_execution_state.root_task_id != root
        return
    with pytest.raises(followup.FollowupRestart) as restart:
        await engine.execute_chat(handler=h, request=q, runtime=r)
    cp = restart.value.delivery_context
    if corrupt:
        cp = json.loads(json.dumps(cp))
        cp['_task_followup']['source_root_task_id'] = str(uuid4())
    if route == 'wrong_user':
        with pytest.raises(TaskError, match='TASK_EXECUTION_REPLAY_SCOPE_CHANGED'):
            replay.restore_task_state(cp, conversation_id=q.conversation_id, actor_user_id=str(uuid4()),
                                      org_id=None, execution_scope=state.execution_identity)
        assert not r.task_execution_state
        return
    r.checkpoint_base = cp
    r.task_execution_state = replay.restore_task_state(cp, conversation_id=q.conversation_id,
        actor_user_id=q.user_id, org_id=None, execution_scope=state.execution_identity)
    assert r.task_execution_state.root_task_id == root and str(root) != r.task_id
    assert rr.KEY not in cp
    h._execute_tool_calls.assert_not_awaited()
    r.task_followup_candidate = None
    r.task_user_changes = inbox.restore(cp, root_task_id=root, owner_task_id=r.task_id)
    direct_loop.restore_plan(r, cp)
    q = replace(q, replay_context=cp)
    p.messages = copy.deepcopy(cp['messages'])
    steps.append('initial')
    if route in ('pick', 'reselect', 'orders', 'conflict', 'corrupt_pick'):
        steps.append('pick')
    if route not in ('same', 'withdrawn'):
        steps.append('read')
    if route == 'discover':
        steps.append('find')
    if route != 'withdrawn':
        steps.append('save')
    else:
        correction = '撤回修改，不保存'
    if route in ('explicit_base','confirm'):
        steps.clear()
        if route == 'confirm':
            from tests.test_chat_input_facts import install_image_acceptance
            install_image_acceptance(monkeypatch,r,h)
    if route == 'redo':
        from tests.test_chat_input_facts import install_image_acceptance
        install_image_acceptance(monkeypatch,r,h)
        steps[:] = ['image']
    if result_route:
        steps[:] = ['result']
    if route == 'view':
        from unittest.mock import Mock
        native = Mock()
        native.resolve.return_value=[dict(type='image',url='https://invalid/photo.png')]
        native.preview.return_value='https://invalid/photo.png'
        monkeypatch.setattr('services.task_execution.image_resources.native_resolver', lambda *_:native)
        steps[:] = ['initial','view']
    if video or route in ('new_draft','same_draft','preload'):
        steps[:] = ([] if route == 'same_draft' else ['initial']) + (['pick'] if route == 'video_pick' else []) + ['video' if video else 'new']
    original = r.safe_point

    async def inject(at, **kwargs):
        if (at == SafePoint.AFTER_TOOL and sent[-1] == 'initial' and route != 'same'
                and not any(i.message == correction for i in r.task_user_changes.items)):
            event = change(r, correction)
            updated = inbox.UserChanges(root_task_id=root, items=(*r.task_user_changes.items, event))
            r.task_user_changes = inbox.merge(r.task_user_changes, updated.model_dump(mode='json'), root_task_id=root)
            r._steer_messages.append(correction)
        result = await original(at, **kwargs)
        if at == SafePoint.AFTER_TOOL and sent[-1] == 'read':
            if route == 'bad_root':
                r.checkpoint_base['_task_followup']['source_root_task_id'] = str(uuid4())
            if route == 'switch_restored':
                restored_window = json.loads(json.dumps(r.checkpoint_base))
                r.checkpoint_base = restored_window
                r.task_execution_state = replay.restore_task_state(restored_window, conversation_id=q.conversation_id,
                    actor_user_id=q.user_id, org_id=None, execution_scope=state.execution_identity)
                r.task_user_changes = inbox.restore(restored_window, root_task_id=root, owner_task_id=r.task_id)
                direct_loop.restore_plan(r, restored_window)
        return result

    monkeypatch.setattr(r, 'safe_point', inject)
    await engine.execute_chat(handler=h, request=q, runtime=r)
    if result_route:
        reader.assert_awaited_once()
        assert resolver.await_count == int(route != 'bad_sha')
        result = json.loads(next(m['content'] for m in reversed(p.messages) if m['role']=='tool'))
        assert result['ok'] == (route == 'result')
        if route != 'result':
            assert result['code'] == ('TASK_CONTINUATION_IMAGE_UNVERIFIED' if route=='bad_sha' else 'TASK_IMAGE_REUSE_RESOURCE_UNAVAILABLE')
        assert state.operations == r.task_execution_state.operations
        return
    if route == 'view':
        assert native.resolve.called
        assert 'continue_current_action' not in str(p.messages[-3:])
        h._execute_tool_calls.assert_not_awaited()
        return
    if route in ('confirm', 'redo'):
        assert len(r.task_execution_state.operations) == 3, str([m['content'] for m in p.messages if m['role']=='tool'][-1])[:650]
        assert r.task_execution_state.operations[:2] == state.operations
        h._execute_tool_calls.assert_awaited_once()
        return
    if route in ('new_draft', 'same_draft','preload'):
        assert len(co.catalog(r.task_execution_state)) == 2, str(p.messages[-2:])[:600]
        return
    if video:
        h._execute_tool_calls.assert_awaited_once()
        return
    latest, = co.catalog(r.task_execution_state)
    assert r.task_execution_state.operations == state.operations
    if route not in ('same','explicit_base'):
        assert sum(i.message == correction and i.delivered for i in r.task_user_changes.items) == 1
    h._execute_tool_calls.assert_not_awaited()
    if route == 'unread':
        assert 'CONTENT_READ_REQUIRED' in str(p.messages)
    if corrupt or route in ('unread', 'stale', 'conflict', 'bad_root', 'corrupt_pick', 'withdrawn'):
        assert not steps and latest['revision'] == 1, str(p.messages[-3:])[:550]
        assert latest['artifact_id'] == saved['artifact_id']
        return
    assert not steps and latest['revision'] == 2, str(p.messages[-3:])[:550]
    _, after, _ = co.load(r.task_execution_state, dict(artifact_id=latest['artifact_id'], item_index=index))
    _, before, _ = co.load(state, dict(artifact_id=saved['artifact_id'], item_index=index))
    assert after.items[index - 1].blocks[0].text == '改为湖景'
    assert [n for n, (a, b) in enumerate(zip(before.items, after.items), 1) if a != b] == [index]


async def _show_published(monkeypatch, previous, prepared, handler, request, history):
    from services.handlers.chat import content_tools
    from services.task_execution import image_resources
    from services.task_execution.image_reference_catalog import for_runtime
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    from services.tools.model_contracts import offered_argument_error
    from unittest.mock import Mock

    child = history['child']
    revision = child['message_revision']
    r, p, h, q, row = fresh_host('展示第二张已发布成图')
    r.conversation_id = request.conversation_id
    r.task_bootstrap = replace(previous.task_bootstrap, task_id=r.task_bootstrap.task_id,
        input_message_id=r.task_bootstrap.input_message_id, original_goal=q.content[0].text)
    q = replace(q, user_id=request.user_id, conversation_id=request.conversation_id)
    q.context_anchor.base_revision = revision
    rr.context(r).update(context_revision=revision, image_results=[dict(source_message_id=child['message_id'],
        content_index=0, task_id=child['child_task_id'], source_sha256=child['part_sha256'])])
    p.execution_context = replace(prepared.execution_context, task_id=r.task_id)
    p.stream_kwargs = {}
    h.db = handler.db
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    resolver = Mock()
    resolver.resolve.return_value = [child['part']]
    resolver.preview.return_value = child['part']['url']
    monkeypatch.setattr(image_resources, 'native_resolver', lambda *_: resolver)
    images = []
    original = r.safe_point

    async def capture_blocks(at, **kwargs):
        for block in (kwargs.get('replay_payload') or {}).get('content_blocks', []):
            if block.get('type') == 'image' and block not in images:
                images.append(block)
        return await original(at, **kwargs)
    monkeypatch.setattr(r, 'safe_point', capture_blocks)

    async def model(**kw):
        attempt = sampled_attempt(kw['tools'], kw.get('tool_choice'))
        if images:
            yield StreamChunk(attempt_context=attempt, finish_reason='stop', content='完成')
            return
        name = content_tools.READ
        args = dict(show_image=for_runtime(r).encode(history['ref']))
        schema = next(t['function']['parameters'] for t in kw['tools'] if t['function']['name'] == name)
        assert not offered_argument_error(name, args, schema)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id='published', name=name, arguments_delta=json.dumps(args))])
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert len(images) == 1 and images[0]['source_message_id'] == child['message_id']
    assert resolver.resolve.call_count == 1
    h._execute_tool_calls.assert_not_awaited()


def _check_repair_projection(runtime, request, results, waiting):
    from services.handlers.chat import repair_receipts
    from services.handlers.chat.actor_sink import _merge_tool_step
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.public_tool_steps import public_blocks, public_step
    old = dict(type='tool_step', tool_call_id='waiting-2', tool_name='generate_image', status='error')
    assert repair_receipts.mark_waiting(old, waiting)
    blocks = [old] + [dict(type='tool_step', tool_name='generate_image', status='completed',
                          tool_call_id=c['id'], execution_status='accepted', business_facts=result.business_facts())
                      for c, result, *_ in results]
    def resolve(parts):
        return repair_receipts.resolved_steps(runtime, request, parts, results, {'image-2', 'image-4'}, None)
    for conflict in ({'restricted': True}, {'business_status': 'unknown'}, {'coverage': 'partial'},
                     {'submission_state': 'uncertain'}, {'dispatch': 'not_started'}):
        bad = copy.deepcopy(blocks)
        bad[1]['business_facts'].update(conflict)
        assert resolve(bad) == []
    assert resolve([old, *blocks]) == []
    assert resolve(blocks[1:]) == []
    assert resolve([dict(old, _waiting_image_slot='other'), *blocks[1:]]) == []
    streamed = public_blocks(blocks)
    changed, = resolve(blocks)
    assert changed['tool_call_id'] == 'image-2'
    assert _merge_tool_step(streamed, public_step(changed))
    saved = [part.model_dump(exclude_none=True) for part in build_content_parts(blocks, fallback_text='')]
    for rows in (streamed, saved, public_blocks(saved)):
        assert rows[1]['resolves_tool_call_ids'] == ['waiting-2']
        assert 'resolves_tool_call_ids' not in rows[2]
        assert '_waiting_image_slot' not in rows[0]
    blocks[0]['business_facts']['restricted'] = True
    assert 'resolves_tool_call_ids' not in public_blocks(blocks)[1]
