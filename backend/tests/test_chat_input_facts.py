"""Isolated Chat host, real request catalog and policy, no external model."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from core.config import get_settings
from schemas.message import TextPart, FilePart
from services.handlers.chat import execution_engine as engine
from services.task_execution import request_resolution as rr
from tests.test_request_resolution import setup_case

CASES = [
    '请读取刚上传的 Excel，汇总总金额，并分别按月份和品类计算金额合计',
    '把这张表按月和品类算一下，只在这里展示',
    '只看列名，不分析数据，不生成文件', '可分析但不要导出', '不要改原件，另存副本',
    '每天 09:00 改 09:05，先展示差异，确认前不要改', '只解释这个词，不查询任务',
    '查本平台当前配置，多个匹配列出', '只修改并保存第三条稿件，先不生图',
    '只讨论，不保存', '确认用已选版本生成', '引用示例‘确认发送’，解释它的意思',
    '先等我确认再发', '不用等我算完，你先汇总，禁止联网',
    '比较两段材料的差异，只回复文字，先不要发送',
]


def host_case(text):
    runtime, prepared, handler, request, rows = setup_case()
    handler.org_id = None
    rows[0].update(task_id=runtime.task_id, text_excerpt=text)
    runtime.checkpoint_base[rr.CONTEXT].update(catalog_version=2, context_revision=8, image_reference_version=1)
    from uuid import UUID
    runtime.task_bootstrap = replace(runtime.task_bootstrap, original_goal=text,
                                     input_message_id=UUID(request.context_anchor.input_message_id))
    prepared.messages[-1]['content'] = text
    request = replace(request, content=[TextPart(text=text), FilePart(
        name='销售.xlsx', mime_type='application/octet-stream', url='https://invalid/private')])
    return runtime, prepared, handler, request


@pytest.mark.asyncio
@pytest.mark.parametrize('planning', [False, True])
@pytest.mark.parametrize('text', CASES)
@pytest.mark.parametrize('router', [False, True])
async def test_verified_input_at_adapter(monkeypatch, text, planning, router):
    runtime, prepared, handler, request = host_case(text)
    if text == CASES[-2]:
        from schemas.media_parts import ImagePart
        request = replace(request, content=[*request.content, ImagePart(url='https://invalid/chart')])
        row = rr.context(runtime)['requests'][0]
        row['images'] = [dict(name='chart.png', reference=dict(message_id=row['message_id'], content_index=2))]
    if text == CASES[-1]:
        request = replace(request, content=[*request.content, FilePart(
            name='对照.xlsx', mime_type='application/octet-stream', url='https://invalid/second')])
    ctx = prepared.execution_context
    prepared.execution_context = replace(ctx, feature_flags={
        **ctx.feature_flags, 'ecom_image_planning_enabled': planning})
    settings = get_settings().model_copy(update=dict(intent_router_enabled=router, skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    from services.adapters.types import StreamChunk
    from services.agent.image.ecommerce_planner import workflow
    from tests.tool_runtime_support import sampled_attempt
    classify = AsyncMock(side_effect=AssertionError('unexpected classification'))
    monkeypatch.setattr(workflow, 'classify_current_window', classify)
    observed = []

    async def model(**kwargs):
        observed.extend(m['content'] for m in kwargs['messages'] if isinstance(m.get('content'), str)
                        and m['content'].startswith('[Model-directed execution]'))
        yield StreamChunk(content='收到。', finish_reason='stop',
                          attempt_context=sampled_attempt(kwargs['tools'], kwargs.get('tool_choice')))

    prepared.adapter.stream_chat = model
    prepared.stream_kwargs = {}
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    classify.assert_not_awaited()
    assert prepared.ecom_workflow is None
    wire = observed[0]
    facts = json.loads(wire.splitlines()[-1])
    assert facts['original_goal'] == text
    current = facts['current_request']
    assert not {'resolution','focused_request','active_request_message_id'} & current.keys()
    assert current['input_facts']['message_id'] == request.context_anchor.input_message_id
    if text == CASES[-2]:
        from services.task_execution.image_reference_catalog import for_runtime
        reference = current['current_turn']['new_uploads'][0]['reference']
        assert for_runtime(runtime).decode(reference) == row['images'][0]['reference']
    assert rr.KEY not in runtime.checkpoint_base
    assert current['current_turn']['text_excerpt'] == text
    assert 'https://invalid' not in wire
    assert current['input_facts']['permission_mode'] == ctx.permission_mode
    attachments = [dict(content_index=1, type='file', name='销售.xlsx')]
    if text == CASES[-1]:
        attachments.append(dict(content_index=2, type='file', name='对照.xlsx'))
    assert current['input_facts']['attachments'] == attachments


@pytest.mark.parametrize('name,args', [
    ('save_task_text', {'document': {'items': []}}),
    ('resume_task_execution', {}),
    ('code_execute', {'code': 'print(1)', 'description': '本地计算'}),
])
def test_legacy_target_check_preserves_effect_boundary_before_action(name, args):
    from tests.test_task_execution_model_bridge import call
    runtime, _, _, request = host_case('只讨论')
    rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    assert rr.check(runtime, request, call(name, args, 'check'))[0] == 'REQUEST_TARGET_ACTION_REQUIRED'


@pytest.mark.parametrize('damage', ['missing', 'owner', 'anchor', 'revision', 'hash', 'duplicate', 'actor'])
def test_unknown_input_never_produces_facts(damage):
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('只说方案，等我确认')
    snapshot = rr.context(runtime)
    rows = snapshot['requests']
    if damage == 'missing':
        rows.pop(0)
    elif damage == 'owner':
        rows[0]['task_id'] = 'other'
    elif damage == 'anchor':
        request.context_anchor.input_message_id = rows[1]['message_id']
    elif damage == 'revision':
        snapshot['context_revision'] += 1
    elif damage == 'hash':
        rows[0]['source_sha256'] = ''
    elif damage == 'duplicate':
        rows.append(rows[0].copy())
    else:
        request = replace(request, user_id='other')
    with pytest.raises(rr.TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        window.chat_input(runtime, request, prepared.execution_context)
    with pytest.raises(rr.TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    assert rr.binding(runtime) is None


def test_selection_is_not_a_grant_or_restore():
    from services.skills.selection import SkillSelection
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('只讨论，不保存')
    request = replace(request, selected_skill=SkillSelection(skill_id='demo', revision='r2'))
    facts = window.chat_input(runtime, request, prepared.execution_context)
    assert facts['selected_skill'] == {'skill_id': 'demo', 'revision': 'r2'}
    assert rr.binding(runtime) is None
    assert window.chat_input(runtime, replace(request, replay_context={'version': 1}),
                             prepared.execution_context) is None
    legacy, prepared, _, request, _ = setup_case()
    assert window.chat_input(legacy, request, prepared.execution_context) is None


@pytest.mark.asyncio
async def test_legacy_policy_cannot_separate_computation_from_export(monkeypatch):
    from services.task_execution import request_window as window
    from services.tools import ToolPolicy, build_legacy_catalog
    from tests.test_request_action_limit import route
    runtime, prepared, _, request, _ = await route(monkeypatch, '可分析但不要导出', 'read', chat=True)
    ctx = replace(prepared.execution_context, action_limit=window.action_limit(runtime, request),
                  feature_flags={'sandbox_enabled': True, 'file_workspace_enabled': True})
    policy = ToolPolicy(build_legacy_catalog())
    for name, arguments in (
        ('code_execute', {'code': "print(pd.read_csv('a.csv').columns)", 'description': '查看表头'}),
        ('code_execute', {'code': 'print(2+2)', 'description': '本地计算'}),
        ('code_execute', {'code': 'open("out.csv", "w").write("4")', 'description': '导出文件'}),
    ):
        assert policy.decide(name, ctx, arguments).outcome == 'deny'
        assert policy.decide(name, replace(ctx, action_limit=None), arguments).outcome == 'allow'


def test_policy_record_is_scoped_and_stale_fallback_is_not_a_user_wait():
    from services.task_execution import request_window as window
    from services.task_execution.direct_loop import context_message
    runtime, prepared, _, request = host_case('只看列名，不分析数据，不生成文件')
    runtime.chat_input_facts = window.chat_input(runtime, request, prepared.execution_context)
    runtime._content_delivery_request = request
    value = rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    window.bind_limit(runtime, request, 'partial_read', [])
    message_id = request.context_anchor.input_message_id
    def model_request():
        return json.loads(context_message(runtime)['content'].splitlines()[-1])['current_request']
    assert 'action_limit' not in value
    for stored in (dict(stage='partial_read', source=message_id), dict(stage='explain', actor='other'),
                   'invalid', dict(stage=None, source='unknown')):
        value['action_limit'] = stored
        assert 'execution_boundary' not in model_request()
        assert window.action_limit(runtime, request) is None
        assert model_request()['input_facts']['host_bounds']['action_limit'] is None


@pytest.mark.parametrize('damage', ['revision', 'row', 'anchor'])
def test_missing_revision_never_downgrades_fresh_window(damage):
    runtime, _, _, request = host_case('只讨论')
    snapshot = rr.context(runtime)
    snapshot.pop('context_revision')
    if damage == 'row':
        snapshot['requests'].pop(0)
    if damage == 'anchor':
        request.context_anchor.input_message_id = snapshot['requests'][1]['message_id']
    with pytest.raises(rr.TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    assert rr.binding(runtime) is None


def test_current_does_not_grant_image_execution():
    runtime, _, _, request = host_case('只讨论')
    rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    assert rr.check_image_execution(runtime, request)[0] == 'REQUEST_TARGET_IMAGE_EXECUTION_NOT_CONFIRMED'


@pytest.mark.asyncio
async def test_same_input_rebuilds_facts_and_limit():
    from services.task_execution import request_window as window
    from services.skills.selection import SkillSelection
    from services.task_execution.direct_loop import context_message
    runtime, prepared, _, request = host_case('只读附件')
    request = replace(request, selected_skill=SkillSelection(skill_id='demo', revision='r2'))
    ctx = replace(prepared.execution_context, permission_mode='ask')
    runtime.chat_input_facts = window.chat_input(runtime, request, ctx)
    runtime._content_delivery_request = request
    before = context_message(runtime)
    from services.conversation_commands import SafePoint
    await runtime.safe_point(SafePoint.BEFORE_MODEL, replay_payload=engine._build_replay_context(
        [*prepared.messages, before], [], 0))
    saved = json.loads(json.dumps(runtime.checkpoint_base))
    runtime.checkpoint_base = json.loads(json.dumps(saved))
    replay = replace(request, replay_context=saved)
    runtime._content_delivery_request = replay
    runtime.chat_input_facts = window.chat_input(runtime, replay, ctx)
    assert runtime.chat_input_facts is not None
    assert context_message(runtime) == before
    assert window.action_limit(runtime, replay) is None
    runtime.checkpoint_base[rr.CONTEXT]['requests'][0]['source_sha256'] = 'b'*64
    with pytest.raises(rr.TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        window.chat_input(runtime, replay, ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize('name,arguments,expected', [
    ('file_search', {'path': 'a.csv'}, 1),
    ('code_execute', {'code': 'open("out.csv","w").write("4")', 'description': '导出文件'}, 0),
])
async def test_offered_call_does_not_turn_input_into_approval(monkeypatch, name, arguments, expected):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case('请分析附件，只在聊天中展示，不要导出。')
    settings = get_settings().model_copy(update=dict(intent_router_enabled=False,
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    prepared.execution_context = replace(prepared.execution_context, feature_flags={
        **prepared.execution_context.feature_flags, 'sandbox_enabled': True, 'file_workspace_enabled': True})
    prepared.core_tools.append(build_legacy_catalog().require(name).to_schema())
    prepared.stream_kwargs = {}
    seen = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        seen.append(kwargs['messages'].copy())
        if len(seen) == 1:
            assert name in {t['function']['name'] for t in kwargs['tools']}
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='isolated', name=name, arguments_delta=json.dumps(arguments))])
            return
        yield StreamChunk(attempt_context=attempt, content='完成核对。', finish_reason='stop')

    async def run(calls, *args, **kwargs):
        raw, = calls
        assert raw['name'] == name and json.loads(raw['arguments']) == arguments
        return [(raw, '隔离回执', False, '隔离回执')]

    prepared.adapter.stream_chat = model
    handler._execute_tool_calls.side_effect = run
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    assert handler._execute_tool_calls.await_count == expected
    assert len(seen) == 2
    if not expected:
        assert 'REQUEST_TARGET_ACTION_REQUIRED' in str(seen[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', ['read', 'invalid', None, 'missing'])
async def test_legacy_reader_at_adapter(monkeypatch, legacy):
    from types import SimpleNamespace
    from services.adapters.types import StreamChunk
    from services.tools import build_legacy_catalog
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case('仅用本地数据，可分析，不要导出文件，也不要联网')
    settings = get_settings().model_copy(update=dict(intent_router_enabled=True, dashscope_api_key='offline',
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    isolate_workflow_db(monkeypatch, request)
    # Exercise the retained compatibility reader independently of ordinary entry.
    monkeypatch.setattr(engine, '_planner_entry', lambda *_: True)
    answer = dict(kind='ordinary_image', mode='new', reuse_through_stage=0, intent='other',
                  image_count=None, image_execution='not_requested',
                  request_context=dict(target=dict(kind='current', basis='current_input'),
                                       focus='current_request', deliveries=[]))
    if legacy != 'missing':
        answer['action_limit'] = legacy
    router = SimpleNamespace(close=AsyncMock(), call_tool_model=AsyncMock(return_value={'choices': [
        {'message': {'tool_calls': [{'function': {'name': 'select_image_workflow',
                                                'arguments': json.dumps(answer)}}]}}]}))
    monkeypatch.setattr('services.intent_router.IntentRouter', lambda: router)
    prepared.execution_context = replace(prepared.execution_context, feature_flags={
        **prepared.execution_context.feature_flags, 'sandbox_enabled': True, 'file_workspace_enabled': True})
    prepared.core_tools.append(build_legacy_catalog().require('code_execute').to_schema())
    prepared.stream_kwargs = {}
    observed = []

    async def model(**kwargs):
        names = {tool['function']['name'] for tool in kwargs['tools']}
        messages = [m['content'] for m in kwargs['messages'] if isinstance(m.get('content'), str)
                    and m['content'].startswith('[Model-directed execution]')]
        current = json.loads(messages[-1].splitlines()[-1])['current_request']
        observed.append((current, names))
        yield StreamChunk(content='已核对。', finish_reason='stop',
                          attempt_context=sampled_attempt(kwargs['tools'], kwargs.get('tool_choice')))

    prepared.adapter.stream_chat = model
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    router.call_tool_model.assert_not_awaited()
    current, names = observed[0]
    assert current['current_turn']['text_excerpt'] == request.content[0].text
    assert 'legacy_action_limit' not in current
    assert 'execution_boundary' not in current
    assert 'code_execute' in names
    handler._execute_tool_calls.assert_not_awaited()


def isolate_workflow_db(monkeypatch, request):
    from unittest.mock import MagicMock
    from types import SimpleNamespace
    from services.agent.image.ecommerce_planner import workflow
    db = MagicMock()
    task = dict(user_id=request.user_id, org_id=None, conversation_id=request.conversation_id,
                status='running', input_message_id=request.context_anchor.input_message_id)
    query = db.table.return_value.select.return_value.eq.return_value
    query.single.return_value.execute.side_effect = [
        SimpleNamespace(data=task),
        SimpleNamespace(data=dict(role='user', content=[part.model_dump() for part in request.content]))]
    query.eq.return_value.neq.return_value.order.return_value.limit.return_value.execute.return_value.data = []
    monkeypatch.setattr(workflow, 'ScopedDatabaseClient', lambda *args: db)


@pytest.mark.asyncio
@pytest.mark.parametrize('restore,route', [
    (False, 'ordinary'), (True, 'ordinary'), (False, 'ambiguous'), (True, 'ambiguous'),
    (False, 'timeout'), (True, 'empty_action')])
@pytest.mark.parametrize('discover', [False, True])
async def test_target_control_remains_available_after_deferred_entry(monkeypatch, restore, discover, route):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case('解释这份材料，不执行。')
    isolate_workflow_db(monkeypatch, request)
    from services.tools import build_legacy_catalog
    if not discover:
        prepared.core_tools.append(build_legacy_catalog().require('code_execute').to_schema())
    prepared.execution_context = replace(prepared.execution_context, feature_flags={
        **prepared.execution_context.feature_flags, 'sandbox_enabled': True})
    if restore:
        if route=='empty_action': runtime.checkpoint_base[rr.KEY]={'action':{'request_context':{}}}
        saved = {**runtime.checkpoint_base, **engine._build_replay_context(prepared.messages, [], 0)}
        request = replace(request, replay_context=json.loads(json.dumps(saved)))
    if route == 'timeout':
        from types import SimpleNamespace
        router = SimpleNamespace(close=AsyncMock(), call_tool_model=AsyncMock(side_effect=TimeoutError))
        monkeypatch.setattr('services.intent_router.IntentRouter', lambda: router)
        monkeypatch.setattr(engine, '_planner_entry', lambda *_: True)
    settings = get_settings().model_copy(update=dict(intent_router_enabled=route == 'timeout', dashscope_api_key='offline',
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    prepared.stream_kwargs = {}
    rounds = []
    offset = int(discover) + int(route == 'ambiguous')

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if route != 'timeout':
            assert prepared.ecom_workflow is None
        rounds.append(kwargs['messages'].copy())
        if discover and len(rounds) == 1:
            assert 'find_available_tools' in {t['function']['name'] for t in kwargs['tools']}
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='find', name='find_available_tools',
                              arguments_delta=json.dumps({'query': 'code_execute'}))])
            return
        if route != 'timeout':
            assert rr.SELECT not in {t['function']['name'] for t in kwargs['tools']}
        if len(rounds)==1+int(discover):
            assert 'code_execute' in {t['function']['name'] for t in kwargs['tools']}
            arguments = {'code': 'open("out.csv","w").write("4")', 'description': '保存结果'}
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='export', name='code_execute', arguments_delta=json.dumps(arguments))])
            return
        yield StreamChunk(attempt_context=attempt, content='说明。', finish_reason='stop')

    prepared.adapter.stream_chat = model
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    handler._execute_tool_calls.assert_not_awaited()
    if route == 'timeout':
        router.call_tool_model.assert_not_awaited()
    assert len(rounds) == 2 + int(discover) and 'REQUEST_TARGET_ACTION_REQUIRED' in str(rounds[-1])


@pytest.mark.parametrize('remove_row', [False, True])
def test_damaged_v2_replay_is_not_a_legacy_grant(remove_row):
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('只讨论')
    rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    snapshot = rr.context(runtime)
    snapshot.pop('context_revision')
    if remove_row:
        snapshot['requests'].pop(0)
    replay = replace(request, replay_context=json.loads(json.dumps(runtime.checkpoint_base)))
    assert rr.check_image_execution(runtime, replay)
    with pytest.raises(rr.TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        window.chat_input(runtime, replay, prepared.execution_context)


def test_unknown_release_source_is_not_permission():
    from services.task_execution import request_window as window
    runtime, _, _, request = host_case('先只看列名')
    value = rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    window.bind_limit(runtime, request, 'partial_read', [])
    value['action_limit'].update(stage=None, source='unverified')
    assert window.action_limit(runtime, request) == 'explain'


@pytest.mark.asyncio
async def test_model_selection_alone_cannot_approve_generation():
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('只讨论，不要生成图片。')
    runtime.chat_input_facts = window.chat_input(runtime, request, prepared.execution_context)
    with pytest.raises(rr.TaskError,match='CHAT_CONTENT_CONTROL_UNAVAILABLE'):
        await rr.select(runtime,request,prepared,dict(intent='generate'))
    assert rr.KEY not in runtime.checkpoint_base


@pytest.mark.parametrize('active,stage,defer', [(True, 'read', False), (False, 'read', True),
                                                (True, None, True)])
def test_only_active_wait_needs_legacy_handling(active, stage, defer):
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('介绍附件')
    runtime.chat_input_facts = window.chat_input(runtime, request, prepared.execution_context)
    row = rr.context(runtime)['requests'][1 if active else 2]
    subject = dict(source_message_id=row['message_id'], source_sha256=row['source_sha256'])
    row['resolution'] = dict(input_message_id=row['message_id'], action_limit=dict(
        stage=stage, subject=subject, source=row['message_id']))
    snapshot = rr.context(runtime)
    focus = next(r for r in snapshot['requests'] if r['message_id'] == rr.active_request(snapshot))
    assert (window.pending_source(snapshot, focus) is None) is defer


def isolated_tools(method):
    from services.tools import Exposure, ToolAvailability, ToolPolicyRules, ToolSpec
    calls = []

    async def compute(args):
        calls.append(sum(args['numbers']))
        return str(calls[-1])

    async def publish(_):
        calls.append('published')
        return 'fixture'

    async def network(_):
        calls.append('network')
        return 'fixture'

    specs, handlers = [], {}
    for name, effect, operation, handler in (
        (method, 'calculate', 'analysis', compute),
        ('persist_copy', 'publish', 'business_write', publish),
        ('remote_lookup', 'network', 'read', network),
    ):
        schema = dict(type='function', function=dict(name=name, description='isolated fixture',
            parameters=dict(type='object', properties={'numbers': dict(type='array', items=dict(type='integer'))},
                            required=['numbers'], additionalProperties=False)))
        specs.append(ToolSpec(name=name, schema=schema, domain='general', availability=ToolAvailability(),
            risk_level='safe', parallelizable=False, cacheable=False, effects=(effect,), executor_type='legacy',
            handler_key=name, exposure=Exposure.PUBLIC, source='fixture',
            policy_rules=ToolPolicyRules(operation=operation, required_permissions=('fixture.' + effect,))))
        handlers['legacy', name] = handler
    return specs, handlers, calls


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['aggregate_rows', 'sum_values'])
@pytest.mark.parametrize('external', [False, True])
async def test_isolated_handlers_with_verified_permissions(method, external):
    """Service layer only. The permission snapshot comes from a trusted test host, not prose."""
    from services.tools import ToolCall, ToolDispatcher, ToolExecutionService, ToolRegistry
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('同一份资料')
    rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    runtime._content_delivery_request = request
    ctx = replace(prepared.execution_context, check_input=window.input_guard(runtime),
                  authorization_snapshot={'permissions': {
                      'fixture.calculate': True, 'fixture.publish': external, 'fixture.network': external}})
    specs, handlers, calls = isolated_tools(method)
    service = ToolExecutionService(ToolRegistry(specs), ToolDispatcher(handlers))
    for spec in specs:
        result = await service.execute(ToolCall(spec.name, spec.name, {'numbers': [10, 20, 30]}), ctx)
        if spec.name != method and not external:
            assert result.decision.reason.startswith('business_permission_required')
        else:
            assert result.decision.outcome == 'allow'
    assert calls == ([60, 'published', 'network'] if external else [60])


@pytest.mark.parametrize('damaged', [None, {}, False, {'stage': False}, {'stage': 'invalid'}])
def test_damaged_policy_record_is_not_a_release_or_user_wait(damaged):
    from services.task_execution import request_window as window
    runtime, _, _, request = host_case('只读')
    value = rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    value['action_limit'] = damaged
    assert window.action_limit(runtime, request) == 'explain'
    with pytest.raises(rr.TaskError, match='REQUEST_TARGET_LIMIT_UNCONFIRMED'):
        rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    assert rr.binding(runtime) is value


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['ambiguous', 'timeout'])
async def test_correct_target_without_grant(failure):
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('解释这份材料')
    runtime.chat_input_facts = window.chat_input(runtime, request, prepared.execution_context)
    runtime.checkpoint_base[rr.KEY]={'status':failure}
    assert not rr.binding(runtime)
    call = dict(name='code_execute', arguments=json.dumps(dict(code='print(60)', description='求和')))
    assert rr.check(runtime, request, call) is None
    assert engine._kernel_scope_error(runtime, prepared.execution_context, call)


@pytest.mark.asyncio
@pytest.mark.parametrize('damage', ['missing', 'unknown', 'shell'])
async def test_actor_damage_cannot_expand_execution(damage):
    from services.conversation_commands import SafePoint
    from services.task_execution import request_window as window
    runtime, prepared, _, request = host_case('只讨论')
    rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
    await runtime.safe_point(SafePoint.BEFORE_MODEL, replay_payload=engine._build_replay_context(
        prepared.messages, [], 0))
    if damage == 'shell':
        rr.binding(runtime)['action'] = {'request_context': {}}
    elif damage == 'missing':
        rr.context(runtime).pop('catalog_version')
    else:
        rr.context(runtime)['catalog_version'] = 77
    replay = replace(request, replay_context=json.loads(json.dumps(runtime.checkpoint_base)))
    try:
        window.chat_input(runtime, replay, prepared.execution_context)
    except rr.TaskError as exc:
        assert str(exc) == 'REQUEST_CONTEXT_READ_UNCONFIRMED'
        return
    assert rr.check(runtime, replay, dict(name='code_execute', arguments=json.dumps(
        dict(code='open("out.csv","w").write("4")', description='保存结果'))))
    assert rr.check_image_execution(runtime, replay)


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['aggregate_rows', 'sum_values', 'code_execute'])
@pytest.mark.parametrize('discover', [False, True])
@pytest.mark.parametrize('external', [False, True, None])
@pytest.mark.parametrize('text', ['仅用本地数据，可分析，不要导出文件，也不要联网', '把这张表的金额算一下，只在这里展示'])
@pytest.mark.parametrize('restore', [False, True])
async def test_chat_host_ceiling(monkeypatch, method, discover, external, text, restore):
    from services import tools
    from services.adapters.types import StreamChunk, ToolCallDelta
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case(text)
    specs, handlers, effects = isolated_tools(method)
    catalog = tools.ToolRegistry(s for s in tools.build_legacy_catalog().specs() if s.name != method)
    for spec in specs:
        catalog.register(spec)
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, catalog)
    monkeypatch.setattr('services.permissions.checker.PermissionChecker.check_many',
                        AsyncMock(return_value={'fixture.calculate', 'fixture.publish', 'fixture.network'}))
    service = tools.ToolExecutionService(catalog, tools.ToolDispatcher(handlers))
    allowed = {method, 'persist_copy', 'remote_lookup'} if external else {method}
    if external is None:
        allowed = set()
    prepared.execution_context = replace(prepared.execution_context,
        authorization_snapshot={'permissions': {'fixture.' + key: True for key in ('calculate', 'publish', 'network')}},
        authorized_tool_names=frozenset(allowed))
    settings = get_settings().model_copy(update=dict(intent_router_enabled=True,
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    prepared.stream_kwargs = {}
    prepared.core_tools.extend(spec.to_schema() for spec in specs if spec.name != method or not discover)
    plan = [('find_available_tools', {'query': method})] if discover else []
    if restore:
        from services.conversation_commands import SafePoint
        await runtime.safe_point(SafePoint.BEFORE_MODEL, replay_payload=engine._build_replay_context(
            prepared.messages, [], 0))
        saved = json.loads(json.dumps(runtime.checkpoint_base))
        runtime.checkpoint_base = json.loads(json.dumps(saved))
        request = replace(request, replay_context=saved)
    plan.extend((spec.name, {'numbers': [10, 20, 30]}) for spec in specs if spec.name in allowed)
    seen = []

    async def model(**kwargs):
        offered = {t['function']['name'] for t in kwargs['tools']}
        assert offered.intersection({'persist_copy', 'remote_lookup'}) == allowed - {method}
        if not allowed:
            assert method not in offered
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if not plan:
            yield StreamChunk(attempt_context=attempt, content='结果为60。', finish_reason='stop')
            return
        name, args = plan.pop(0)
        assert name in offered
        seen.append(name)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id=name, name=name, arguments_delta=json.dumps(args))])

    async def run(calls, *args, **kwargs):
        raw, = calls
        assert rr.binding(runtime) is None and runtime.chat_input_facts
        result = await service.execute(tools.ToolCall(raw['id'], raw['name'], json.loads(raw['arguments'])),
                                       prepared.execution_context)
        assert result.decision.outcome == 'allow'
        return [(raw, str(effects[-1]), False, str(effects[-1]))]

    prepared.adapter.stream_chat = model
    handler._execute_tool_calls.side_effect = run
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    if not allowed:
        assert not plan and not effects
        handler._execute_tool_calls.assert_not_awaited()
        return
    assert not plan and seen[-len(allowed)] == method
    assert effects == ([60, 'published', 'network'] if external else [60])


def test_host_bounds_bind_scope_without_exposing_private_paths():
    from services.task_execution.request_window import chat_input
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    runtime, prepared, _, request = host_case('只看表头')
    access = ResourceAccessBoundary((ResourceRule(('read',), paths=('private/input.xlsx',)),),
                                    source='fixture', known=True)
    ctx = replace(prepared.execution_context, resource_access=access.as_dict(),
                  resource_versions={'private/input.xlsx': 'v1'}, authorized_tool_names=frozenset())
    def bounds(**changes):
        return chat_input(runtime, request, replace(ctx, **changes))['host_bounds']
    original = bounds()
    assert original['read'] == 'scoped'
    assert 'private' not in json.dumps(original)
    assert bounds(resource_versions={'private/input.xlsx': 'v2'})['resource_versions'] != original['resource_versions']
    assert bounds(authorized_tool_names=None)['tool_ceiling'] != original['tool_ceiling']
    assert bounds(resource_access={})['read'] == 'unknown'
    assert bounds(resource_access={'known': True})['read'] == 'invalid'
    assert bounds(resource_access=ResourceAccessBoundary(known=True).as_dict())['read'] == 'denied'


@pytest.mark.asyncio
@pytest.mark.parametrize('with_plan', [True, False])
@pytest.mark.parametrize('damage', ['none', 'authorized', 'new_missing', 'row','digest','subject','revision','untagged', 'context', 'shell', 'binding', 'version', 'task', 'anchor',
                                      'new_input', 'corrected', 'legacy_wait'])
async def test_restored_actor_with_plan_cannot_gain_write(monkeypatch, damage, with_plan):
    from services.conversation_commands import SafePoint
    from services.task_execution.direct_loop import restore_plan
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from tests.test_task_execution_model_bridge import call
    from tests.test_model_directed_loop import execute
    from tests.tool_runtime_support import sampled_attempt

    text = '计算并保存结果。' if damage == 'authorized' else '只讨论，不执行'
    original, first, host, request = host_case(text)
    if damage == 'authorized':
        from services.tools.resource_access import resource_boundary
        ctx = first.execution_context
        first.execution_context = replace(ctx, resource_access=resource_boundary(ctx).as_dict(),
            permission_mode='auto', authorized_tool_names=frozenset({'code_execute'}),
            feature_flags={**ctx.feature_flags, 'sandbox_enabled': True, 'file_workspace_enabled': True})
    from services.task_execution import request_window as window
    original.chat_input_facts = window.chat_input(original, request, first.execution_context)
    legacy = damage in ('none','context','shell','binding','legacy_wait')
    if legacy:
        original.checkpoint_base[rr.KEY]={'action_limit':dict(stage='explain',source='old-classifier')}
    if with_plan:
        await execute(original, first, host, request, [call('update_task_plan', {'steps': [
        {'step': '整理资料', 'status': 'in_progress'}]}, 'plan')])
    await original.safe_point(SafePoint.BEFORE_MODEL, replay_payload=engine._build_replay_context(
        first.messages, [], 1))
    saved = json.loads(json.dumps(original.checkpoint_base))
    assert '_task_bootstrap' in saved and rr.CONTEXT in saved
    assert ('_task_direct_plan' in saved) == with_plan
    assert (rr.KEY in saved) == legacy
    if damage=='row':
        saved[rr.CONTEXT]['requests'].pop(0)
    if damage=='digest':
        saved[rr.CONTEXT]['requests'][0]['source_sha256']='invalid'
    if damage=='subject':
        request=replace(request,user_id='other')
    if damage=='revision':
        saved[rr.CONTEXT]['context_revision']+=1
    if damage=='untagged':
        del saved[rr.CONTEXT]['catalog_version']
    if damage in ('context','new_missing'):
        del saved[rr.CONTEXT]
    if damage == 'binding':
        del saved[rr.KEY]
    if damage == 'shell':
        saved[rr.KEY]['action'] = dict(intent='explain', request_context=dict(deliveries=[]))
    if damage == 'version':
        saved[rr.CONTEXT]['catalog_version'] = 99
    if damage in ('task', 'anchor'):
        if damage=='task':
            saved[rr.CONTEXT]['requests'][0]['task_id']='other'
        else:
            saved[rr.CONTEXT]['input_message_id']='other'
    runtime, prepared, handler, _ = host_case(text)
    runtime.task_id, runtime.conversation_id = original.task_id, original.conversation_id
    runtime.task_bootstrap = original.task_bootstrap
    runtime.checkpoint_base = json.loads(json.dumps(saved))
    restore_plan(runtime, saved)
    if with_plan:
        assert runtime.task_direct_plan.steps[0].status == 'in_progress'
    request = replace(request, replay_context=saved)
    prepared.messages = saved['messages']
    handler.db = host.db
    prepared.execution_context = replace(first.execution_context, feature_flags={
        **first.execution_context.feature_flags, 'sandbox_enabled': True})
    prepared.core_tools.append(build_legacy_catalog().require('code_execute').to_schema())
    prepared.stream_kwargs = {}
    settings = get_settings().model_copy(update=dict(skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    offered = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        offered.append({item['function']['name'] for item in kwargs['tools']})
        if len(offered) == 1 and 'code_execute' in offered[0]:
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='write', name='code_execute', arguments_delta=json.dumps(
                    dict(code='open("result.csv","w").write("4")', description='保存结果')))])
            return
        yield StreamChunk(attempt_context=attempt, content='只讨论。', finish_reason='stop')

    prepared.adapter.stream_chat = model
    # The authorized case reaches dispatch. Return its actual actor ID so the
    # host can pair the fixture response just like a real handler response.
    async def completed(batch, *args, **kwargs):
        assert [c['name'] for c in batch] == ['code_execute']
        return [(batch[0], 'fixture result', False, 'fixture result')]

    handler._execute_tool_calls.side_effect = completed
    invalid = damage in ('context', 'new_missing', 'version', 'task', 'anchor', 'row',
                         'subject', 'revision', 'digest', 'untagged')
    try:
        await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    except rr.TaskError as exc:
        assert not offered
        assert invalid and str(exc) == 'REQUEST_CONTEXT_READ_UNCONFIRMED'
    else:
        assert not invalid
        assert offered and 'code_execute' in offered[0]
    if damage in ('binding', 'new_input', 'corrected', 'none'):
        assert rr.binding(runtime) is None
    if damage == 'authorized':
        handler._execute_tool_calls.assert_awaited_once()
    else:
        handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('name,text,stage,args', [
    ('web_search', '只解释，不许执行或联网', 'explain', {'query': '城市气候'}),
    ('file_search', '只定位文件，不分析数据，不生成文件', 'partial_read', {'path': 'a.csv'}),
    ('code_execute', '只看列名，不分析数据，不生成文件', 'partial_read',
     {'code': "print(pd.read_csv('a.csv', nrows=0).columns)", 'description': '查看列名'}),
])
@pytest.mark.parametrize('source', ['legacy', 'host', 'saved', 'revoked', 'v1_host'])
@pytest.mark.parametrize('discover', [False, True])
async def test_existing_controls_reach_ordinary_turn(monkeypatch, name, text, stage, args, source, discover):
    from services.task_execution import request_window as window
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case(text)
    if source == 'v1_host':
        for key in ('catalog_version', 'image_reference_version', 'context_revision'):
            rr.context(runtime).pop(key)
    if source == 'legacy':
        isolate_workflow_db(monkeypatch, request)
        monkeypatch.setattr(engine, '_planner_entry', lambda *_: True)
        route = dict(kind='ordinary_image', mode='new', reuse_through_stage=0,
                     intent='other', action_limit=stage, image_execution='not_requested',
                     request_context=dict(target=dict(kind='current', basis='current_input'), focus='current_request'))
        monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window',
                            AsyncMock(return_value=route))
    if source == 'saved':
        rr.freeze(runtime, request, {'kind': 'current', 'basis': 'current_input'})
        window.bind_limit(runtime, request, stage, [])
        request = replace(request, replay_context=json.loads(json.dumps(runtime.checkpoint_base)))
    prepared.execution_context = replace(prepared.execution_context,
        action_limit=stage if source in ('host', 'v1_host') else None,
        authorized_tool_names=frozenset() if source == 'revoked' else None,
        feature_flags={**prepared.execution_context.feature_flags, 'file_workspace_enabled': True, 'sandbox_enabled': True})
    if not discover:
        prepared.core_tools.append(build_legacy_catalog().require(name).to_schema())
    settings = get_settings().model_copy(update=dict(skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    prepared.stream_kwargs = {}
    seen = []
    rounds = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        offered = {t['function']['name'] for t in kwargs['tools']}
        seen.append(offered)
        rounds.append(kwargs["messages"].copy())
        if discover and len(seen) == 1 and 'find_available_tools' in offered:
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='find', name='find_available_tools',
                              arguments_delta=json.dumps({'query': name}))])
        elif name in offered and len(seen) == 1 + discover:
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='attempt', name=name, arguments_delta=json.dumps(args))])
        else:
            yield StreamChunk(attempt_context=attempt, content='说明。', finish_reason='stop')

    prepared.adapter.stream_chat = model
    async def dispatch(batch, *unused, **kwargs):
        raw, = batch
        assert raw['name'] == name and json.loads(raw['arguments']) == args
        return [(raw, '隔离核对', False, '隔离核对')]
    handler._execute_tool_calls.side_effect = dispatch
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    if source in ('legacy', 'saved'):
        assert any(name in offered for offered in seen)
        if name == "code_execute":
            # An available computation tool still requires a bound action.
            handler._execute_tool_calls.assert_not_awaited()
            assert "REQUEST_TARGET_ACTION_REQUIRED" in str(rounds[-1])
        else:
            handler._execute_tool_calls.assert_awaited_once()
    else:
        handler._execute_tool_calls.assert_not_awaited()
        assert seen and all(name not in offered for offered in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize('plan', [True, False])
async def test_executor_never_refreshes_orphaned_decision(plan):
    import asyncio
    from tests.test_chat_generation_executor import _DB, _ReplayCheckpointStore, _task, _claim
    from services.handlers.chat.executor import ChatGenerationExecutor
    store = _ReplayCheckpointStore()
    payload = {rr.KEY: {'input_message_id': 'input-1'}, '_task_bootstrap': {'input': {'model_directed': True}}}
    if plan:
        payload['_task_direct_plan'] = {'steps': []}
    store.read_result = {'outcome': 'found', 'payload': payload}
    row = dict(id='input-1', conversation_id='conv-1', turn_id='turn-1', role='user',
               content=[{'type': 'text', 'text': '原消息'}])
    executor = ChatGenerationExecutor(_DB(row), lambda _: None, replay_checkpoint_store=store)
    with pytest.raises(RuntimeError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        await executor.execute(_task(), _claim(), asyncio.Event())
    assert not store.calls


@pytest.mark.asyncio
async def test_completed_receipt_is_not_a_new_operation_without_catalog():
    import asyncio
    from tests.test_chat_generation_executor import _DB, _ReplayCheckpointStore, _task, _claim
    from services.handlers.chat.executor import ChatGenerationExecutor
    store = _ReplayCheckpointStore()
    result = [{'type': 'text', 'text': '已完成'}]
    store.read_result = dict(outcome='found', payload={
        'checkpoint_kind': 'commit_ready', 'result_content': result, 'usage': {}, 'credits_cost': 0,
        rr.KEY: {'input_message_id': 'input-1'}})
    row = dict(id='input-1', conversation_id='conv-1', turn_id='turn-1', role='user',
               content=[{'type': 'text', 'text': '原消息'}])
    executor = ChatGenerationExecutor(_DB(row), lambda _: None, replay_checkpoint_store=store)
    receipt = await executor.execute(_task(), _claim(), asyncio.Event())
    assert receipt.result_content == result and not store.calls


def without_planner(monkeypatch):
    import sys
    for module in ('workflow', 'arguments'):
        monkeypatch.setitem(sys.modules, 'services.agent.image.ecommerce_planner.' + module, None)


def test_file_timeout_does_not_import_planner(monkeypatch):
    from services.tools import ToolPolicy, ToolCall, ToolResult, build_legacy_catalog
    _, prepared, _, _ = host_case('查找文件')
    ctx = replace(prepared.execution_context, feature_flags={'file_workspace_enabled': True})
    call = ToolCall('find', 'file_search', {'query': 'sales'})
    decision = ToolPolicy(build_legacy_catalog()).decide(call.name, ctx, call.arguments)
    without_planner(monkeypatch)
    result = ToolResult.from_exception(TimeoutError(), call=call, context=ctx, decision=decision,
                                       handler_started=True)
    assert result.status == 'timeout'


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['你好', '汇总工作表', '介绍这份资料'])
async def test_no_planner_for_first_message(monkeypatch, text):
    from services.adapters.types import StreamChunk
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case(text)
    prepared.execution_context = replace(prepared.execution_context, feature_flags={
        **prepared.execution_context.feature_flags, 'ecom_image_planning_enabled': False,
        'chat_image_async_enabled': False})
    settings = get_settings().model_copy(update=dict(intent_router_enabled=False, skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    prepared.stream_kwargs = {}
    without_planner(monkeypatch)
    seen = []

    async def model(**kwargs):
        offered = {tool['function']['name']: tool['function'] for tool in kwargs['tools']}
        assert rr.SELECT not in offered
        seen.append(list(offered))
        yield StreamChunk(content='收到', finish_reason='stop',
                          attempt_context=sampled_attempt(kwargs['tools'], kwargs.get('tool_choice')))

    prepared.adapter.stream_chat = model
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    assert seen and 'image_execution' not in str(seen)
    assert rr.KEY not in runtime.checkpoint_base


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['save_task_text', 'web_search', 'code_execute', 'csv'])
@pytest.mark.parametrize('prior', ['none', 'pending_video', 'shell', 'fields', 'defaults'])
async def test_original_tools_without_planner(monkeypatch, operation, prior):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from services.task_execution.content_objects import objects
    from tests.tool_runtime_support import sampled_attempt
    runtime, prepared, handler, request = host_case('核对总数并保存一段文字')
    if prior == 'pending_video':
        runtime.task_content_groups = [dict(artifact_id='prior-video', revision=2,
            root_task_id=rr.context(runtime)['requests'][2]['root_task_id'], title='旧视频',
            confirmation_tool='generate_video',
            items=[dict(item_index=i, title=str(i), awaiting_confirmation=i in (2, 3)) for i in (1, 2, 3)])]
        runtime.checkpoint_base['_media_decisions_v1'] = {'version': 1, 'items': []}
    if prior in ('shell', 'fields', 'defaults'):
        frozen = rr.freeze(runtime, request, dict(kind='current', basis='current_input'))
        frozen['action'] = dict(intent='explain', request_context=dict(deliveries=[]))
        if prior in ('fields', 'defaults'):
            frozen['action'].update(image_count=None)
            frozen['action']['request_context']['media'] = {} if prior == 'fields' else dict(approved=[], wait_for=[], wait_all=False)
        request = replace(request, replay_context=json.loads(json.dumps(runtime.checkpoint_base)))
    name = 'code_execute' if operation == 'csv' else operation
    args = {'save_task_text': {'text': '本次核对的合计为 60。'},
            'web_search': {'query': '本地市场'},
            'code_execute': {'code': 'print(10 + 20 + 30)', 'description': '计算金额'},
            'csv': {'code': 'open("out.csv","w").write("60")', 'description': '导出'}}[operation]
    prepared.execution_context = replace(prepared.execution_context, feature_flags={
        **prepared.execution_context.feature_flags, 'sandbox_enabled': True,
        'ecom_image_planning_enabled': False, 'chat_image_async_enabled': False})
    if name != 'save_task_text':
        prepared.core_tools.append(build_legacy_catalog().require(name).to_schema())
    prepared.stream_kwargs = {}
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=prepared))
    settings = get_settings().model_copy(update=dict(intent_router_enabled=False, skill_catalog_enabled=False,
        skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    without_planner(monkeypatch)
    seen = []

    async def model(**kwargs):
        seen.append(kwargs['tools'])
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if len(seen) == 1:
            assert name in {tool['function']['name'] for tool in kwargs['tools']}
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id='work', name=name, arguments_delta=json.dumps(args))])
            return
        yield StreamChunk(attempt_context=attempt, content='完成核对。', finish_reason='stop')

    async def run(calls, *unused, **kwargs):
        raw, = calls
        assert raw['name'] == name and json.loads(raw['arguments']) == args
        return [(raw, '隔离回执', False, '隔离回执')]

    prepared.adapter.stream_chat = model
    handler._execute_tool_calls.side_effect = run
    await engine.execute_chat(handler=handler, request=request, runtime=runtime)
    assert seen
    if name == 'save_task_text':
        assert len(objects(runtime.task_execution_state)) == 1
    assert handler._execute_tool_calls.await_count == int(name == 'web_search')


@pytest.mark.asyncio
async def test_ordinary_selection_is_scoped_to_referenced_draft(monkeypatch):
    from services.task_execution import request_window as window
    from tests.test_task_execution_model_bridge import call
    runtime, prepared, _, request = host_case('修改第三项')
    runtime.chat_input_facts = window.chat_input(runtime, request, prepared.execution_context)
    row = rr.context(runtime)['requests'][2]
    runtime.task_content_groups = [dict(artifact_id='saved', revision=3,
        root_task_id=row['root_task_id'], title='材料', items=[
            dict(item_index=i, title=str(i)) for i in (1, 2, 3)])]
    without_planner(monkeypatch)
    assert rr.KEY not in runtime.checkpoint_base
    assert rr.check(runtime, request, call('save_task_text', {'text': '独立的文字材料'})) is None
    base = dict(artifact_id='saved', revision=3, item_index=3)
    assert rr.check(runtime, request, call('save_task_text', {'base': base})) is None
    assert rr.check(runtime,request,call('save_task_text',{'base':dict(base,item_index=1)})) is None
    for field, value in [('revision',2),('artifact_id','other')]:
        assert rr.check(runtime, request, call('save_task_text', {'base': {**base, field: value}}))


def fresh_host(text):
    r, p, h, q = host_case(text)
    catalog = rr.context(r)
    row = catalog['requests'][0]
    row.update(root_task_id=r.task_id)
    catalog.update(requests=[row], context_revision=0)
    q = replace(q, content=q.content[:1], context_anchor=type(q.context_anchor)(input_message_id=row["message_id"], base_revision=0))
    p.messages[0]['content'] = '新对话'
    return r, p, h, q, row


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['text', 'text_image', 'missing', 'missing_image', 'continue',
                                  'draw', 'draw_current', 'draw_accept', 'draw_independent_image', 'draw_selected_image', 'draw_wait', 'draw_limit', 'draw_other', 'probe', 'probe_csv', 'sum', 'csv',
                                  'probe_query', 'query', 'probe_cancel', 'probe_failure', 'draw_kernel',
                                  'full', 'full_csv', 'probe_full', 'probe_full_csv',
                                  'missing_continue', 'missing_continue_image', 'continue_image',
                                  'draw_edit', 'draw_edit_selected', 'draw_edit_wrong', 'draw_edit_wait',
                                  'draw_edit_other', 'draw_edit_denied', 'draw_edit_conflict',
                                  'full_revoked', 'full_limited', 'full_workspace_off', 'full_interactive', 'full_scoped', 'full_expired',
                                  'draw_edit_revoked', 'probe_success', 'probe_manual', 'probe_unselected', 'probe_read_first', 'probe_read_last', 'bad_continue_image'])
async def test_fresh_chat(monkeypatch, case):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from services.task_execution import content_objects, image_resources
    from tests.tool_runtime_support import sampled_attempt
    from tests.test_skill_runtime import Source, item
    from schemas.media_parts import ImagePart
    import asyncio
    from unittest.mock import Mock

    draw = case.startswith('draw')
    ordered_read = case in ('probe_read_first', 'probe_read_last')
    planning = ordered_read or case in ('probe_success', 'probe_manual', 'probe_unselected')
    probe = case.startswith('probe')
    edit = case.startswith('draw_edit')
    full = 'full' in case
    kernel = full or probe or case in ('sum', 'csv', 'query')
    text = ('生成一张湖景壁纸' if draw else '计算总和' if kernel else '保存以下文字')
    if full:
        text = '用代码计算10+20+30，并导出为CSV。'
    if edit:
        text = '把刚上传的图片改成傍晚的湖景色调'
    if 'continue' in case:
        text = '保存以下文字，然后查询本地数据'
    if planning:
        text = '用上传的商品图做五套主图方案，先不要生成。'
    r, p, h, q, row = fresh_host(text)
    if case.endswith('_image') or edit or planning:
        q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
        row['images'] = [dict(name='photo.png', reference=dict(message_id=row['message_id'], content_index=1))]
        assert content_objects.current_source_images(q)
        from services.task_execution.image_reference_catalog import for_runtime
        ref = for_runtime(r).encode(row['images'][0]['reference'])
        if case in ('draw_edit_wrong', 'draw_edit_conflict'):
            q = replace(q, content=[*q.content, ImagePart(url='https://invalid/other.png', workspace_path='images/other.png')])
            row['images'].append(dict(name='other.png', reference=dict(message_id=row['message_id'], content_index=2)))
            ref, other = [for_runtime(r).encode(image['reference']) for image in row['images']]
    assert not rr.binding(r) and not r.task_execution_state and not q.replay_context
    server = item('ecommerce-main-images', tools=('plan_ecommerce_images', 'web_search') if ordered_read else ('plan_ecommerce_images',), coordination={
        'kind': 'workflow', 'claims': [
            {'scope': 'image.planning', 'method': 'ecommerce.server_plan', 'actions': ['plan']}]})
    if case == 'probe_manual':
        from services.skills.selection import SkillSelection
        q = replace(q, selected_skill=SkillSelection(skill_id=server.skill_key, revision=server.revision))
    # A manual request resolves through the live catalog. Other probes inject
    # a stale candidate deliberately to exercise the control boundary.
    from services.skills.resolver import SkillResolver
    from tests.test_skill_resolver import context as catalog_scope
    rows = SkillResolver().select(catalog_scope(), [server]) if case == 'probe_manual' else [server]
    source = Source(rows, body='按用户要求准备商品主图方案。')
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=draw, intent_router_enabled=draw or probe,
        skill_catalog_enabled=kernel, skill_runtime_enabled=kernel, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    isolate_workflow_db(monkeypatch, q)
    verified = case in ('draw', 'draw_current', 'draw_accept', 'draw_independent_image', 'draw_selected_image', 'draw_wait', 'draw_limit')
    route = dict(kind='ordinary_image', mode='new', reuse_through_stage=0,
        intent='generate' if verified else 'other', image_count=1 if verified else None,
        image_execution='requested' if verified else 'not_requested',
        request_context=dict(target=dict(kind='current', basis='current_input'), focus='current_request',
                             deliveries=['image'] if verified else []))
    if edit:
        target = dict(kind='image', basis='current_input', source_message_id=row['message_id'], content_index=1)
        route.update(intent='edit', image_count=1, image_execution='requested',
                     request_context=dict(target=target, focus='selected_target', deliveries=['image']))
        if case == 'draw_edit_conflict':
            target['content_index'] = 2
        if case == 'draw_edit_other':
            route.update(intent='other', image_execution='not_requested')
        if case == 'draw_edit_wait':
            route['request_context']['media'] = dict(tool='generate_image', wait_all=True)
    # Explicit planning must not require the old classifier to agree.
    if case == 'draw_limit':
        route.update(action_limit='explain')
    if case == 'draw_wait':
        route['request_context']['media'] = dict(tool='generate_image', wait_all=True)
    classify = AsyncMock(return_value=route)
    if case in ('probe_cancel', 'probe_failure'):
        monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.EcommerceWorkflow.initialize',
            AsyncMock(side_effect=asyncio.CancelledError if case == 'probe_cancel' else RuntimeError('isolated')))
    monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window', classify)
    if case.startswith('missing'):
        without_planner(monkeypatch)
    resolver = Mock(side_effect=PermissionError('ISOLATED_RESOURCE_BOUNDARY'))
    monkeypatch.setattr(image_resources, 'native_resolver', resolver)
    p.stream_kwargs = {}
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'sandbox_enabled': True, 'ecom_image_planning_enabled': kernel, 'chat_image_async_enabled': draw or planning})
    steps = []
    if full:
        from services.tools.resource_access import resource_boundary
        p.execution_context = replace(p.execution_context, permission_mode='auto',
            resource_access=resource_boundary(p.execution_context).as_dict(),
            authorized_tool_names=frozenset({'code_execute'}),
            feature_flags={**p.execution_context.feature_flags, 'file_workspace_enabled': True})
    if case in ('full_interactive', 'full_scoped', 'full_expired'):
        from services.tools.resource_access import ResourceAccessBoundary, ResourceRule, resource_boundary
        boundary = resource_boundary(p.execution_context)
        if case == 'full_scoped':
            boundary = ResourceAccessBoundary((ResourceRule(('read',), paths=('only.xlsx',)),), 'selection', True)
        if case == 'full_expired':
            boundary = replace(boundary, expires_at=1)
        p.execution_context = replace(p.execution_context, resource_access=boundary.as_dict(),
            authorized_tool_names=None if case == 'full_interactive' else frozenset({'code_execute'}))
    if case == 'full_workspace_off':
        p.execution_context = replace(p.execution_context,
            feature_flags={**p.execution_context.feature_flags, 'file_workspace_enabled': False})
    if planning:
        p.core_tools.append(build_legacy_catalog().require('plan_ecommerce_images').to_schema())
    if case in ('draw_current','draw_edit_selected','draw_selected_image'):
        steps.append(('find_available_tools',dict(query='generate_image')))
    if probe and case not in ('probe_manual', 'probe_unselected'):
        steps.append(('activate_skill', dict(skill_id=server.skill_key)))
    if ordered_read:
        p.core_tools.append(build_legacy_catalog().require('web_search').to_schema())
        steps.insert(0 if case == 'probe_read_first' else 1, ('web_search', dict(query='材质')))
    if planning:
        pass
    elif case.endswith('query'):
        p.core_tools.append(build_legacy_catalog().require('web_search').to_schema())
        steps.append(('web_search', dict(query='湖景')))
    elif draw or kernel:
        name = 'generate_image' if draw else 'code_execute'
        p.core_tools.append(build_legacy_catalog().require(name).to_schema())
        steps.append((name, dict(draft=dict(title='湖景', body='湖面波光粼粼，远山倒映在湖中。')) if draw else
            dict(code='open("result.csv","w").write("60")' if case.endswith('csv') else 'print(10+20+30)',
                 description='核算金额')))
        if edit:
            steps[-1][1]['draft']['materials'] = [dict(reference=other if case == 'draw_edit_wrong' else ref,
                                                       role='编辑底图', usage='input')]
        if case == 'draw_kernel':
            p.core_tools.append(build_legacy_catalog().require('code_execute').to_schema())
            steps.append(('code_execute', dict(code='print(10+20+30)', description='核算金额')))
    elif case.endswith('continue_image'):
        steps.append(('save_task_text', dict(document=dict(items=[dict(blocks=[dict(text='示例文字说明。')],
            materials=[dict(reference={'image_ref': 'invalid'} if case == 'bad_continue_image' else ref, role='核对所存说明的示例图', usage='analysis')])]), continue_execution=True)))
    else:
        steps.append(('save_task_text', dict(text='第一幕，湖面波光粼粼，远山倒映在湖中。', continue_execution='continue' in case)))
    sent = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if steps:
            name, args = steps.pop(0)
            assert name in {t['function']['name'] for t in kwargs['tools']}
            if name in ('generate_image', 'code_execute') and case.endswith('revoked'):
                p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
            if case == 'full_limited':
                p.initial_request_limit = 'explain'
            sent.append(name)
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id=str(len(sent)), name=name, arguments_delta=json.dumps(args))])
        else:
            if planning:
                assert '按用户要求准备商品主图方案' not in str(kwargs['messages'])
                assert 'plan_ecommerce_images' not in {t['function']['name'] for t in kwargs['tools']}
            yield StreamChunk(attempt_context=attempt, content='本次结束。', finish_reason='stop')

    p.adapter.stream_chat = model
    h._execute_tool_calls.return_value = []
    if case in ('draw_accept', 'draw_independent_image', 'draw_selected_image', 'draw_edit', 'draw_edit_selected'):
        install_image_acceptance(monkeypatch, r, h)
        if edit or case in ('draw_independent_image','draw_selected_image'):
            resolver.side_effect = None
            resolver.return_value.known_sources.return_value = []
    if full:
        async def run(calls, *args, **kwargs):
            raw, = calls
            assert raw['name'] == 'code_execute'
            from services.tools import ToolPolicy
            decision = ToolPolicy(build_legacy_catalog()).decide(raw['name'], p.execution_context, json.loads(raw['arguments']))
            assert decision.outcome == 'allow' and decision.reason == 'resource_notice'
            return [(raw, '隔离回执', False, '隔离回执')]
        h._execute_tool_calls.side_effect = run
    if case in ('probe_cancel', 'probe_failure'):
        await engine.execute_chat(handler=h, request=q, runtime=r)
        from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
        EcommerceWorkflow.initialize.assert_not_awaited()
        assert not rr.binding(r) and not getattr(r, 'workflow_projection', None)
        assert not p.ecom_workflow and '_ecom_workflow' not in q.params
        source.load.assert_not_awaited()
        return
    if ordered_read or case.endswith('query'):
        async def query(calls, *args, **kwargs):
            raw, = calls
            assert raw['name'] == 'web_search'
            if ordered_read:
                return [(raw, '外部查询服务不可用', True, '外部查询服务不可用')]
            return [(raw, '隔离结果', False, '隔离结果')]
        h._execute_tool_calls.side_effect = query
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert not steps
    assert bool(sent) == (case not in ('probe_manual', 'probe_unselected'))
    if case in ('probe_unselected', 'probe_manual'):
        source.load.assert_not_awaited()
        assert not r.skill_runtime.active and not p.ecom_workflow
    elif probe:
        assert 'SKILL_PLANNING_UNAVAILABLE' in str(p.messages)
        assert not rr.binding(r) and not getattr(r, 'workflow_projection', None) and not r.skill_runtime.active
        source.load.assert_not_awaited()
    if not kernel and not draw:
        assert len(content_objects.objects(r.task_execution_state)) == int(case != 'bad_continue_image')
    if not probe: assert rr.KEY not in r.checkpoint_base
    if case not in ('draw_edit', 'draw_edit_selected'):
        # Old route hints are never read. Only a real reference conflict
        # or revocation stops these proposals. Different live references go through the resolver.
        assert resolver.call_count == int(draw and case not in ('draw_accept', 'draw_independent_image', 'draw_selected_image', 'draw_edit_revoked'))
    classify.assert_not_awaited()
    if draw:
        assert not p.ecom_workflow and not getattr(r, "workflow_projection", None)
    if case in ('draw_accept', 'draw_independent_image', 'draw_selected_image', 'draw_edit', 'draw_edit_selected'):
        h._execute_tool_calls.assert_awaited_once()
        assert r.task_execution_state.operations[0].status == 'accepted'
        from services.task_execution.completion import image_progress
        assert image_progress(r, q) == dict(expected=1, covered=1, published=0)
        assert '已受理' in rr.image_status_reply(r, q)
    elif ordered_read:
        assert sent == (['web_search', 'activate_skill'] if case == 'probe_read_first' else ['activate_skill', 'web_search'])
        h._execute_tool_calls.assert_awaited_once()
        assert not p.ecom_workflow and '_ecom_workflow' not in q.params
        assert not h._execute_tool_calls.await_args.kwargs.get('ecom_workflow_bound')
    elif case in ('full', 'full_csv', 'probe_full', 'probe_full_csv', 'full_interactive') or case.endswith('query'):
        h._execute_tool_calls.assert_awaited_once()
    else:
        h._execute_tool_calls.assert_not_awaited()


def install_image_acceptance(monkeypatch, r, h):
    from types import SimpleNamespace
    from uuid import UUID, uuid4
    from services.tools import ToolCall
    from services.tools.catalog import build_capability_catalog
    from services.task_execution.contracts import TaskState
    from services.agent.agent_result import AgentResult
    from services.task_execution.reducer import reserve_operation, record_operation
    from services.task_execution.image_binding import bind_image_call

    r.task_operation_store = SimpleNamespace(registry=build_capability_catalog())
    prepare = AsyncMock(side_effect=lambda args, *_a, **_kw: (args, [dict(content_index=1,content_sha256='a'*64)] if args.get('mode') == 'image_to_image' else [], None))
    monkeypatch.setattr('services.task_execution.image_resources.create_resolver',
                        lambda *_: SimpleNamespace(prepare_request=prepare))

    async def accept(calls, *args, **kwargs):
        if len(calls) > 1:
            return [result for raw in calls for result in await accept([raw])]
        raw, = calls
        assert 'confirmation_proposal' not in json.loads(raw['arguments'])
        parsed = ToolCall(raw['id'], raw['name'], json.loads(raw['arguments']))
        bound = bind_image_call(r.task_execution_state, parsed, build_capability_catalog())
        owner = UUID(r.task_id)
        state, op, _ = reserve_operation(r.task_execution_state, expected_revision=r.task_execution_state.revision,
            step_id=bound.step_id, capability='platform.generate_image', effect_key=bound.effect_key, effect_version=1,
            arguments=json.loads(raw['arguments']), owner_task_id=owner, invocation_id=parsed.call_id)
        op = op.model_copy(update={'tool_name': 'generate_image', 'owner_turn_id': UUID(r.turn_id)})
        state = TaskState.model_validate({**state.model_dump(), 'operations': (*state.operations[:-1], op)})
        r.task_execution_state = record_operation(state, op.id, owner_task_id=owner,
            status='accepted', receipt_ref='task:' + str(uuid4()))
        result = AgentResult('隔离受理', metadata={'accepted': True, 'completed': False})
        return [(raw, result, False, '已受理')]

    h._execute_tool_calls.side_effect = accept


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["work_first", "read_first"])
@pytest.mark.parametrize("action", ["draw", "stale", "save", "bad_read"])
async def test_fresh_chat_independent_siblings(monkeypatch, order, action):
    """Use the offered tools and real host; no provider, storage or search IO."""
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.task_execution import content_objects
    from services.task_execution.pending_batch import pending_calls
    from services.tools import build_legacy_catalog
    from services.tools.model_contracts import offered_argument_error
    from tests.tool_runtime_support import sampled_attempt
    r, p, h, q, _ = fresh_host('查找合同，并处理这份材料。')
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=True,
        skill_catalog_enabled=False, skill_runtime_enabled=False, skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    p.execution_context = replace(p.execution_context, feature_flags={
        **p.execution_context.feature_flags, 'chat_image_async_enabled': True})
    p.core_tools.extend(build_legacy_catalog().require(name).to_schema()
                        for name in ('generate_image', 'file_search'))
    p.stream_kwargs = {}
    install_image_acceptance(monkeypatch, r, h)
    accept = h._execute_tool_calls.side_effect
    observed = []
    async def dispatch(batch, *args, **kwargs):
        results = []
        for raw in batch:
            observed.append(raw['name'])
            if raw['name'] == 'generate_image':
                results.extend(await accept([raw]))
            else:
                assert raw['name'] == 'file_search' and json.loads(raw['arguments']) == {'keyword': '合同'}
                results.append((raw, '查询完成', False, '查询完成'))
        return results
    h._execute_tool_calls.side_effect = dispatch
    batches = []
    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if batches:
            yield StreamChunk(attempt_context=attempt, content='结束。', finish_reason='stop')
            return
        tools = {t['function']['name']: t['function']['parameters'] for t in kwargs['tools']}
        work = ('generate_image', dict(draft=dict(title='湖景', body='湖面波光粼粼，远山倒映在湖中。')))
        if action == 'stale':
            work = ('generate_image', dict(image_ref='img_old_1', edit_instruction='改背景'))
        if action == 'save':
            work = (content_objects.SAVE, dict(text='第一幕，湖面波光粼粼，远山倒映在湖中。'))
        read = ('file_search', dict(query='合同') if action=='bad_read' else dict(keyword='合同'))
        batch = [work, read] if order=='work_first' else [read, work]
        for name, args in batch:
            if (name, args) != work or action!='stale':
                assert bool(offered_argument_error(name, args, tools[name])) == (name=='file_search' and action=='bad_read')
        batches.append(batch)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=i, id=str(i), name=name, arguments_delta=json.dumps(args))
            for i, (name, args) in enumerate(batch)])
    p.adapter.stream_chat = model
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert pending_calls(p.messages)[0] == ()
    assert len(batches)==1
    assert observed.count('file_search') == int(action!='bad_read')
    assert observed.count('generate_image') == int(action in ('draw','bad_read'))
    if action=='save':
        assert len(content_objects.objects(r.task_execution_state))==1
    if action=='stale':
        assert 'IMAGE_REFERENCE_UNKNOWN_OR_STALE' in str(p.messages)
    if action=='bad_read':
        assert 'MODEL_TOOL_ARGUMENTS_INVALID' in str(p.messages)
    if action in ('draw','bad_read'):
        assert [op.status for op in r.task_execution_state.operations]==['accepted']


def test_only_actual_references_propagate_a_rejection():
    from services.handlers.chat.content_tools import dependent_ids
    def call(key, name, **args):
        return dict(id=key, name=name, arguments=json.dumps(args))
    base = dict(artifact_id='draft-a', revision=1, item_index=2)
    calls = [
        call('lookup', 'file_search', keyword='合同'),
        call('read', 'file_read', path='${lookup.path}'),
        call('save', 'save_task_text', base=base, updates=[dict(text='{{read.body}}')]),
        call('image', 'generate_image', content_source=base),
        call('other', 'generate_image', content_source=dict(base, artifact_id='draft-b')),
        call('unrelated', 'file_search', keyword='lookup.xlsx'),
        call('filename', 'file_search', keyword='lookup.status.xlsx'),
        call('literal', 'file_search', keyword='file_search.status.xlsx'),
    ]
    for batch in (calls, calls[::-1]):
        assert dependent_ids(batch, {'lookup'}) == {'lookup', 'read', 'save', 'image'}
        assert dependent_ids(batch, {'image'}) == {'image', 'save'}
        assert dependent_ids(batch, {'unrelated'}) == {'unrelated'}


async def run_fresh_steps(monkeypatch, host, steps, *, source=None, revoke=False, method="code_execute"):
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.tools import build_legacy_catalog
    from tests.tool_runtime_support import sampled_attempt
    r, p, h, q, row = host
    settings = get_settings().model_copy(update=dict(chat_inline_image_enabled=False, intent_router_enabled=False,
        skill_catalog_enabled=bool(source), skill_runtime_enabled=bool(source), skill_recommendations_enabled=False))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    if source:
        monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    p.stream_kwargs = {}
    p.core_tools.append(build_legacy_catalog().require(method).to_schema())
    p.execution_context = replace(p.execution_context, feature_flags={**p.execution_context.feature_flags,
        'sandbox_enabled': True, 'file_workspace_enabled': True, 'ecom_image_planning_enabled': bool(source),
        'chat_image_async_enabled': False})
    offered = []
    dispatched = []

    async def model(**kwargs):
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if steps:
            name, args = steps.pop(0)
            tools = {tool['function']['name']: tool['function'] for tool in kwargs['tools']}
            assert name in tools
            offered.append(name)
            if name == method and revoke:
                p.execution_context = replace(p.execution_context, authorized_tool_names=frozenset())
            yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
                ToolCallDelta(index=0, id=str(len(offered)), name=name, arguments_delta=json.dumps(args))])
        else:
            yield StreamChunk(attempt_context=attempt, content='本次结束。', finish_reason='stop')

    async def isolated(calls, *args, **kwargs):
        raw, = calls
        assert raw['name'] == method
        dispatched.append(json.loads(raw['arguments']))
        return [(raw, '隔离回执', False, '隔离回执')]

    p.adapter.stream_chat = model
    h._execute_tool_calls.side_effect = isolated
    await engine.execute_chat(handler=h, request=q, runtime=r)
    assert not steps and offered
    return dispatched


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['direct', 'report', 'rejected'])
@pytest.mark.parametrize('scope', ['workspace', 'missing', 'unknown', 'expired', 'file', 'root_path', 'revoked', 'malformed', 'bad_directory', 'listed_only'])
@pytest.mark.parametrize('export', [False, True])
async def test_fresh_workspace_scope(monkeypatch, method, scope, export):
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule, resource_boundary
    from tests.test_skill_runtime import Source, item
    host = fresh_host('用代码计算10+20+30，并导出为CSV。')
    r, p, h, q, row = host
    boundary = resource_boundary(p.execution_context)
    if scope == 'expired':
        boundary = replace(boundary, expires_at=1)
    if scope == 'unknown':
        boundary = replace(boundary, known=False)
    if scope in ('file', 'root_path'):
        path = '.' if scope == 'root_path' else 'only.xlsx'
        boundary = ResourceAccessBoundary((ResourceRule(('read',), paths=(path,)),), 'selection', True)
        if scope == 'root_path':
            assert boundary.permits('read', '.') and not boundary.permits('read', 'only.xlsx')
    access = {} if scope == 'missing' else {'rules': []} if scope == 'malformed' else boundary.as_dict()
    if scope == 'bad_directory':
        access['rules'][0]['directories'] = '.'
    if scope == 'listed_only':
        access = {}
    p.execution_context = replace(p.execution_context, resource_access=access,
        authorized_tool_names=frozenset({'code_execute'}) if scope == 'listed_only' else None)
    original_access = p.execution_context.resource_access
    steps = []
    source = None
    if method != 'direct':
        key = 'report' if method == 'report' else 'ecommerce-main-images'
        source = Source([item(key, tools=('code_execute',))], body='核对计算结果。')
        steps.append(('activate_skill', dict(skill_id=key)))
        if method == 'rejected':
            isolate_workflow_db(monkeypatch, q)
            route = dict(kind='ordinary_image', mode='new', reuse_through_stage=0, intent='other',
                request_context=dict(target=dict(kind='current', basis='current_input'), focus='current_request'))
            monkeypatch.setattr('services.agent.image.ecommerce_planner.workflow.classify_current_window',
                                AsyncMock(return_value=route))
    args = dict(code='open("out.csv","w").write("60")' if export else 'print(10+20+30)', description='核对金额')
    steps.append(('code_execute', args))
    dispatched = await run_fresh_steps(monkeypatch, host, steps, source=source, revoke=scope == 'revoked')
    if method == 'report':
        assert key in r.skill_runtime.active
        source.load.assert_awaited_once()
    elif method == 'rejected':
        assert 'SKILL_PLANNING_UNAVAILABLE' in str(p.messages) and not rr.binding(r)
    assert p.execution_context.resource_access == original_access
    assert dispatched == ([args] if scope == 'workspace' else [])


@pytest.mark.asyncio
@pytest.mark.parametrize('selection', ['direct', 'current', 'image'])
@pytest.mark.parametrize('missing', [False, True])
@pytest.mark.parametrize('follow', ['stop', 'allowed', 'revoked', 'invalid'])
async def test_fresh_analysis_save(monkeypatch, selection, missing, follow):
    from schemas.media_parts import ImagePart
    from services.task_execution import content_objects
    from services.task_execution.image_reference_catalog import for_runtime
    from services.tools.resource_access import resource_boundary
    r, p, h, q, row = fresh_host('把本轮上传的图片仅作为分析参考，保存这段文字，然后查询本地数据。')
    q = replace(q, content=[*q.content, ImagePart(url='https://invalid/photo.png', workspace_path='images/photo.png')])
    row['images'] = [dict(name='photo.png', reference=dict(message_id=row['message_id'], content_index=1))]
    ref = for_runtime(r).encode(row['images'][0]['reference'])
    p.execution_context = replace(p.execution_context, resource_access=resource_boundary(p.execution_context).as_dict())
    planner = AsyncMock(side_effect=AssertionError('ordinary save initialized planner'))
    monkeypatch.setattr(engine, '_prepare_planner', planner)
    if missing:
        without_planner(monkeypatch)
    steps = []
    if selection != 'direct':
        steps.append(('find_available_tools',dict(query='save_task_text' if selection=='current' else 'read_conversation_text')))
    material = dict(reference=ref if follow != 'invalid' else {'image_ref': 'invalid'},
                    role='核对所存说明的示例图', usage='analysis')
    item = dict(blocks=[dict(text='示例文字说明。')], materials=[material])
    steps.append(('save_task_text', dict(document=dict(items=[item]), continue_execution=follow != 'stop')))
    args = dict(code='print(10+20+30)', description='核对本地金额')
    if follow in ('allowed', 'revoked'):
        steps.append(('code_execute', args))
    calls = await run_fresh_steps(monkeypatch, (r, p, h, q, row), steps, revoke=follow == 'revoked')
    planner.assert_not_awaited()
    assert rr.KEY not in r.checkpoint_base
    saved = content_objects.objects(r.task_execution_state)
    assert len(saved) == int(follow != 'invalid')
    if saved:
        record = content_objects.ContentRecord.model_validate_json(saved[0].inline_text)
        material, = record.document.items[0].materials
        assert material.usage == 'analysis' and material.reference.message_id == row['message_id']
        assert material.reference.content_index == 1
    assert calls == ([args] if follow == 'allowed' else [])
