"""Authenticated input -> frozen scope -> real tool loop, no network or business calls."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
from services.task_execution import request_resolution as rr, request_window as window
from services.tools import ToolPolicy, ToolCall, ToolExecutionService, build_legacy_catalog
from tests.test_request_resolution import setup_case
from tests.test_model_directed_loop import execute
from tests.test_task_execution_model_bridge import call

CURRENT = {'kind': 'current', 'basis': 'current_input'}
WAIT = '先告诉我你准备怎么分析，等我确认后再执行。'


async def route(monkeypatch, text, stage, *, error=None, followup=None, correction=None, corrected_relation=False, chat=False):
    r, p, h, q, rows = followup[:5] if followup else setup_case()
    rows[0]['text_excerpt'] = text
    r.checkpoint_base[rr.CONTEXT].update(catalog_version=2, context_revision=q.context_anchor.base_revision)
    rows[0]['task_id'] = r.task_id
    p.messages[-1]['content'] = text
    w = object.__new__(EcommerceWorkflow)
    w.runtime, w.request, w.handler = r, q, h
    w.route = w.previous = None
    w.save = AsyncMock()
    w.input = [{'type': 'text', 'text': text}]
    answer = dict(kind='ordinary_image', mode='new', reuse_through_stage=0, intent='other',
                  image_count=None, image_execution='not_requested',
                  action_limit=stage,
                  request_context=dict(target=CURRENT, focus='current_request',
                                       deliveries=['file'], continue_delivery=True))
    if chat:
        answer['request_context']['deliveries'] = []
    if followup:
        if followup[5] is not None:
            answer['same_subject'] = followup[5]
        if stage is None:
            answer.pop('action_limit')
    if error == 'intent':
        answer.update(intent='generate', image_execution='not_requested')
    elif error == 'target':
        answer['request_context']['target'] = dict(kind='request', basis='active_request',
                                                  source_message_id=str(uuid4()))
    elif error == 'schema':
        answer['request_context']['invalid'] = True
    router = SimpleNamespace(close=AsyncMock(), call_tool_model=AsyncMock(return_value={'choices': [
        {'message': {'tool_calls': [{'function': {'name': 'select_image_workflow',
                                                'arguments': json.dumps(answer)}}]}}]}))
    if correction:
        import copy
        valid = router.call_tool_model.return_value
        invalid = copy.deepcopy(valid)
        fn = invalid['choices'][0]['message']['tool_calls'][0]['function']
        bad = json.loads(fn['arguments'])
        bad['request_context']['deliveries'] = ['code_execute']
        fn['arguments'] = json.dumps(bad)
        if followup[5] is False:
            answer['same_subject'] = corrected_relation
        answer['action_limit'] = correction
        valid['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = json.dumps(answer)
        router.call_tool_model.side_effect = [invalid, valid]
    from core.config import get_settings
    settings = get_settings().model_copy(update=dict(intent_router_enabled=True, dashscope_api_key='offline',
                                                    intent_router_model='offline', intent_router_timeout=5))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.intent_router.IntentRouter', lambda: router)
    await w.identify()
    if chat:
        w.prepared, w.activated = p, AsyncMock()
        p.ecom_workflow = w
    if correction:
        assert router.call_tool_model.await_count == 2
    elif error is None:
        router.call_tool_model.assert_awaited_once()
    sent = router.call_tool_model.await_args.kwargs
    assert json.loads(sent['text'])['raw_user_input'][0]['text'] == text
    if followup:
        assert json.loads(sent['text'])['available_context']['pending_action_limit'] == rows[1]['resolution']['action_limit']['stage']
        assert 'same_subject' in sent['tools'][0]['function']['parameters']['properties']
    assert 'action_limit' in sent['tools'][0]['function']['parameters']['properties']
    if error is None:
        assert window.action(r, q).request_context['continue_delivery']
    else:
        assert rr.binding(r)['rejection']['code'] == {
            'intent':'IMAGE_EXECUTION_NOT_CONFIRMED', 'target':'REQUEST_TARGET_NOT_VISIBLE',
            'schema':'IMAGE_WORKFLOW_ARGUMENTS_INVALID'}[error]
    return r, p, h, q, rows


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['auto', 'ask', 'plan'])
@pytest.mark.parametrize('text,stage', [(WAIT,'explain'), ('请先讲思路，得到我点头再动附件。','explain'),
    ('只读资料，不要制作报告。','read'), ('只读列名，别导出。','partial_read'),
    ('直接分析',None), ('不需要等我确认',None), ('“等确认”是表中的文字，直接分析。',None)])
async def test_same_calls_despite_wrong_delivery(monkeypatch, mode, text, stage):
    r, p, h, q, rows = await route(monkeypatch, text, stage)
    assert window.action_limit(r,q) == stage
    ctx = replace(p.execution_context, permission_mode=mode, action_limit=window.action_limit(r,q),
                  feature_flags={'sandbox_enabled':True,'file_workspace_enabled':True})
    policy = ToolPolicy(build_legacy_catalog())
    for name, allowed in [('file_search',stage in (None,'read')),
                          ('code_execute',stage is None)]:
        decision = policy.decide(name,ctx,{})
        assert (decision.outcome == 'allow') == allowed
    if stage == 'explain':
        p.execution_context = ctx
        await execute(r,p,h,q,[call('file_search',{'path':'orders.csv'},'a'),
                               call('code_execute',{'code':'print(1)'},'b')])
        h._execute_tool_calls.assert_not_awaited()
        assert [m['tool_call_id'] for m in p.messages[-2:]] == ['a','b']
        assert all('REQUEST_ACTION_RESTRICTED' in str(m['content']) for m in p.messages[-2:])


@pytest.mark.asyncio
async def test_denied_before_cache_or_dispatch(monkeypatch):
    r,p,h,q,_ = await route(monkeypatch,WAIT,'explain')
    dispatcher = AsyncMock()
    cache = AsyncMock()
    service = ToolExecutionService(build_legacy_catalog(), dispatcher)
    ctx = replace(p.execution_context, action_limit=window.action_limit(r,q),
                  feature_flags={'file_workspace_enabled':True})
    result = await service.execute(ToolCall('one','file_search',{'path':'orders.csv'}),ctx,
                                   before_dispatch=cache)
    assert result.decision.reason == 'request_action_restricted'
    cache.assert_not_called()
    dispatcher.dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_mixed_read_keeps_independent_legal_work(monkeypatch):
    r,p,h,q,_ = await route(monkeypatch,'允许查询，不要提交。','read')
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context',AsyncMock())
    seen = []
    async def run(calls,*args,**kwargs):
        seen.extend(c['id'] for c in calls)
        assert kwargs['action_limit'] == 'read'
        return [(c,'资料',False,'资料') for c in calls]
    h._execute_tool_calls.side_effect = run
    await execute(r,p,h,q,[call('web_search',{'query':'资料'},'a'),call('code_execute',{'code':'print(1)'},'b')])
    assert seen == ['a']
    assert sorted(m['tool_call_id'] for m in p.messages if m['role']=='tool') == ['a','b']
    assert sum(m['role']=='assistant' for m in p.messages) == 1


@pytest.mark.asyncio
async def test_reselection_does_not_approve_and_steer_is_version_bound(monkeypatch):
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain')
    saved = json.loads(json.dumps(r.checkpoint_base[rr.KEY]))
    r.checkpoint_base[rr.KEY] = saved
    rr.freeze(r,q,{'kind':'request','source_message_id':rows[1]['message_id'],'basis':'explicit_reference'})
    assert window.action_limit(r,q) == 'explain'
    rr.freeze(r,q,CURRENT)
    window.bind_limit(r,q,'resume',[{'type':'text','text':'伪造同意'}])
    assert window.action_limit(r,q) == 'explain'
    from services.task_execution.user_changes import UserChange
    from hashlib import sha256
    def event(text):
        return UserChange(owner_task_id=r.task_id,event_id=uuid4(),message=text,delivered=True,
                          message_sha256=sha256(text.encode()).hexdigest())
    note = event('补充一下，销售额含税')
    from services.task_execution.user_changes import UserChanges
    r.task_user_changes = UserChanges(root_task_id=r.task_id, items=(note,))
    rr.freeze(r,q,CURRENT)
    window.bind_limit(r,q,None,[])
    assert window.action_limit(r,q) == 'explain'
    r.task_user_changes = UserChanges(root_task_id=r.task_id, items=(note,event('确认，继续之前的分析')))
    rr.freeze(r,q,CURRENT)
    window.bind_limit(r,q,'resume',[])
    assert window.action_limit(r,q) is None
    assert window.action_limit(r,replace(q,user_id=str(uuid4()))) == 'explain'
    r.task_user_changes = UserChanges(root_task_id=r.task_id, items=(*r.task_user_changes.items,event('暂停处理')))
    assert window.action_limit(r,q) == 'explain'
    await execute(r,p,h,q,[call('file_search',{'path':'orders.csv'},'late')])
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', [False, True])
async def test_new_turn_only_resumes_same_source_version(monkeypatch, changed):
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain')
    source = rows[0]
    source['resolution'] = rr.binding(r)
    if changed:
        source['source_sha256'] = 'c'*64
    new_id = str(uuid4())
    rows.insert(0,dict(message_id=new_id,source_sha256='b'*64,text_excerpt='继续吧'))
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = new_id
    r.checkpoint_base.pop(rr.KEY)
    r.task_id = str(uuid4())
    q = replace(q, task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=new_id,base_revision=9))
    from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
    frame = ImageRequestContext(
        target={'kind':'request','source_message_id':source['message_id'],'basis':'explicit_reference'},
        focus='selected_target', deliveries=['file'], continue_delivery=True,
    )
    rr.freeze_frame(r, q, frame, 'other')
    window.bind_limit(r,q,'resume',[{'type':'text','text':'继续吧'}])
    assert window.action_limit(r,q) == ('explain' if changed else None)
    await check_analysis(monkeypatch,r,p,h,q,expected=0 if changed else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['intent', 'target', 'schema'])
async def test_invalid_business_route_keeps_user_boundary(monkeypatch,error):
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain',error=error)
    assert window.action_limit(r,q) == 'explain'
    rr.freeze(r,q,CURRENT)
    await execute(r,p,h,q,[call('file_search',{'path':'orders.csv'},'analyze')])
    assert 'REQUEST_ACTION_RESTRICTED' in str(p.messages[-1]['content'])
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage,text',[('explain',WAIT), ('read','仅阅读材料不要保存')])
async def test_host_save_cannot_bypass_limit(monkeypatch,stage,text):
    r,p,h,q,_ = await route(monkeypatch,text,stage)
    p.content_controls_available = True
    document = {'title':'摘要','items':[{'title':'第一条','body':'列表说明。'}]}
    await execute(r,p,h,q,[call('save_task_text',{'document':document},'writer')])
    assert 'REQUEST_ACTION_RESTRICTED' in str(p.messages[-1]['content'])
    assert not r.task_execution_state or not r.task_execution_state.artifacts
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_correction_back_to_waiting_request_recovers_limit(monkeypatch):
    from services.agent.image.ecommerce_planner.workflow import WorkflowBinding
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain')
    source = rows[0]
    source['resolution'] = r.checkpoint_base.pop(rr.KEY)
    now = str(uuid4())
    rows.insert(0,dict(message_id=now,source_sha256='b'*64,text_excerpt='补充一下，销售额含税。',images=[]))
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = now
    r.task_id = str(uuid4())
    q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=now,base_revision=9))
    rows[0]['task_id'] = r.task_id
    rr.context(r)['context_revision'] = q.context_anchor.base_revision
    rr.freeze(r,q,CURRENT)
    window.bind_limit(r,q,None,[{'type':'text','text':rows[0]['text_excerpt']}])
    assert window.action_limit(r,q) is None
    w = object.__new__(EcommerceWorkflow)
    w.runtime, w.request, w.save = r, q, AsyncMock()
    w.value = WorkflowBinding(kind='ordinary_image', root_task_id=r.task_id, window_task_id=r.task_id,
                              generation_run_id=str(uuid4()), intent='other')
    p.ecom_workflow = w
    result = await rr.select(r,q,p,{'intent':'other','request_context':{
        'focus':'selected_target','target':dict(kind='request',basis='explicit_reference',
                                                 source_message_id=source['message_id'])}})
    assert result['status'] == 'target_selected'
    assert window.action_limit(r,q) == 'explain'
    await execute(r,p,h,q,[call('file_search',{'path':'orders.csv'},'late')])
    h._execute_tool_calls.assert_not_awaited()
    assert 'REQUEST_ACTION_RESTRICTED' in str(p.messages[-1]['content'])


@pytest.mark.asyncio
@pytest.mark.parametrize('cached',[False,True])
async def test_new_input_during_parallel_wait_prevents_cache_delivery_and_dispatch(monkeypatch,cached):
    import asyncio
    from services.task_execution.contracts import TaskError
    r,p,h,q,_ = await route(monkeypatch,'只读不导出','read')
    r._content_delivery_request = q
    ctx = replace(p.execution_context,action_limit=window.action_limit(r,q),
                  check_input=window.input_guard(r),feature_flags={'file_workspace_enabled':True})
    dispatcher = AsyncMock()
    service = ToolExecutionService(build_legacy_catalog(),dispatcher)
    both = asyncio.Barrier(3)
    release = asyncio.Event()
    async def before(*args):
        await both.wait()
        await release.wait()
        return object() if cached else None
    running = [asyncio.create_task(service.execute(ToolCall(str(i),'file_search',{}),ctx,
                          before_dispatch=before)) for i in range(2)]
    await asyncio.wait_for(both.wait(),3)
    r.task_user_changes = SimpleNamespace(items=(SimpleNamespace(owner_task_id=r.task_id,
            event_id=uuid4(),message_sha256='stop',delivered=False),))
    release.set()
    results = await asyncio.gather(*running,return_exceptions=True)
    assert all(isinstance(e,TaskError) and str(e)=='TASK_USER_INPUT_CHANGED' for e in results)
    dispatcher.dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_discovery_and_mixed_actions_observe_scope_without_new_approval(monkeypatch):
    from services.handlers.chat.content_tools import discover
    from tests.test_tool_policy import context
    from services.handlers.chat.tool_loop import request_rejections
    r,_,_,q,_ = await route(monkeypatch,'只看已有材料，不提交','read')
    ctx = context(action_limit=window.action_limit(r,q))
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    assert discover(ctx,'file_search',registry=registry)
    assert not discover(ctx,'code_execute',registry=registry)
    assert not discover(replace(ctx,action_limit='explain'),'file_search',registry=registry)
    assert policy.decide('file_search',ctx,{}).outcome == 'allow'
    assert policy.decide('file_delete',ctx,{}).outcome == 'deny'
    assert policy.decide('file_delete',replace(ctx,action_limit=None),{}).outcome == 'require_confirmation'
    calls = [call('manage_scheduled_task',{'action':'list'},'list'),
             call('manage_scheduled_task',{'action':'create'},'create')]
    assert set(request_rejections(calls,ctx)) == {'create'}
    assert policy.decide('manage_scheduled_task',ctx,{'action':'list'}).outcome == 'allow'
    assert policy.decide('manage_scheduled_task',ctx,{'action':'create'}).outcome == 'deny'


@pytest.mark.asyncio
async def test_partial_read_no_full_preparation_or_existing_output(monkeypatch):
    r,p,h,q,_ = await route(monkeypatch,'只看列名，先不要导出','partial_read')
    prepare = AsyncMock(side_effect=AssertionError('unexpected source preparation'))
    monkeypatch.setattr('services.task_execution.content_source.prepare_calls',prepare)
    await execute(r,p,h,q,[call('file_search',{'path':'orders.csv'},'f'),
                           call('code_execute',{'code':'print(42)'},'c'),
                           call('generate_image',{'prompt':'test'},'i')])
    assert all('REQUEST_ACTION_RESTRICTED' in str(m['content']) for m in p.messages[-3:])
    prepare.assert_not_called()
    h._execute_tool_calls.assert_not_awaited()


async def check_analysis(monkeypatch,r,p,h,q,*,expected):
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context',AsyncMock())
    p.execution_context = replace(p.execution_context,task_id=r.task_id,
                                  feature_flags={'file_workspace_enabled':True,'sandbox_enabled':True})
    async def run(calls,*args,**kwargs):
        assert len(calls)==1 and calls[0]['name']=='code_execute'
        return [(calls[0],'分析完成',False,'分析完成')]
    h._execute_tool_calls.side_effect = run
    await execute(r,p,h,q,[call('code_execute',{'code':"print(pd.read_csv('orders.csv'))", 'description':'分析表格'},'file')])
    assert h._execute_tool_calls.await_count == expected, str(p.messages[-1]["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize('text',['直接分析','不需要等我确认','“等我确认”是表格示例，直接分析。'])
async def test_ordinary_analysis_reaches_handler_once(monkeypatch,text):
    r,p,h,q,_ = await route(monkeypatch,text,None)
    await check_analysis(monkeypatch,r,p,h,q,expected=1)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', [None, 'read'])
async def test_frozen_cache_hit_does_not_rescan_history_or_rehash_input(monkeypatch,stage):
    from unittest.mock import Mock
    from services.task_execution.contracts import TaskError
    from services.tools import ToolResult
    r,p,h,q,rows = await route(monkeypatch,'可以查询资料' if not stage else '仅允许查阅资料',stage)
    r._content_delivery_request = q
    revision = Mock(wraps=window.input_revision)
    history = Mock(wraps=window.previous_limit)
    monkeypatch.setattr(window,'input_revision',revision)
    monkeypatch.setattr(window,'previous_limit',history)
    limit = window.action_limit(r,q)
    assert limit == stage
    assert revision.call_count == int(stage is not None)
    revision.reset_mock()
    ctx = replace(p.execution_context,action_limit=limit,check_input=window.input_guard(r),
                  feature_flags={'file_workspace_enabled':True})
    dispatcher = AsyncMock()
    service = ToolExecutionService(build_legacy_catalog(),dispatcher)
    async def hit(call,context,decision):
        return ToolResult.wrap('已验证的缓存结果',call=call,context=context,decision=decision)
    result = await service.execute(ToolCall('cached','file_search',{}),ctx,before_dispatch=hit)
    assert result.raw == '已验证的缓存结果'
    dispatcher.dispatch.assert_not_called()
    revision.assert_not_called()
    history.assert_not_called()
    rr.freeze(r,q,dict(kind='request',basis='explicit_reference',source_message_id=rows[1]['message_id']))
    with pytest.raises(TaskError,match='TASK_USER_INPUT_CHANGED'):
        ctx.check_input()


@pytest.mark.asyncio
async def test_old_checkpoint_resolves_history_only_at_restore(monkeypatch):
    from unittest.mock import Mock
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain')
    old = rows[0]
    old['resolution'] = r.checkpoint_base.pop(rr.KEY)
    now = str(uuid4())
    rows.insert(0,dict(message_id=now,source_sha256='b'*64,text_excerpt='补充一点'))
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = now
    r.task_id = str(uuid4())
    q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=now,base_revision=9))
    record = rr.freeze(r,q,dict(kind='request',basis='explicit_reference',source_message_id=old['message_id']))
    record.pop('action_limit')
    history = Mock(wraps=window.previous_limit)
    monkeypatch.setattr(window,'previous_limit',history)
    window.restore_limit(r)
    assert window.action_limit(r,q) == 'explain'
    await check_analysis(monkeypatch,r,p,h,q,expected=0)
    history.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('related,stage,expected', [
    (True, None, 'partial_read'), (False, None, None),
    (True, 'read', 'read'), (True, 'resume', None), (None, None, 'explain'), ('false', None, 'explain')])
async def test_current_followup_scope(monkeypatch, related, stage, expected):
    r,p,h,q,rows = await route(monkeypatch, WAIT, 'partial_read')
    source = rows[0]
    source['resolution'] = r.checkpoint_base.pop(rr.KEY)
    mid = str(uuid4())
    text = {None:'只帮我设计报告结构，不要生成文件。','read':'可以阅读，不生成。','resume':'确认，继续。'}[stage]
    if related is False:
        text = '分析另一份新文件。'
    rows.insert(0,dict(message_id=mid,source_sha256='b'*64,text_excerpt=text,images=[],root_task_id=str(uuid4())))
    r.checkpoint_base[rr.CONTEXT]['input_message_id'] = mid
    r.task_id = str(uuid4())
    q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=mid,base_revision=9))
    await route(monkeypatch,text,stage,followup=(r,p,h,q,rows,related))
    assert window.action_limit(r,q) == expected
    await check_analysis(monkeypatch,r,p,h,q,expected=int(expected is None))


@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['target','intent','schema',None])
async def test_pending_subject_survives_correction_and_next_turn(monkeypatch,error):
    r,p,h,q,rows = await route(monkeypatch, WAIT, 'partial_read')
    for stage,text in [(None,'只设计结构'),('resume','确认可以执行。')]:
        rows = rr.context(r)['requests']
        rows[0]['resolution'] = r.checkpoint_base.pop(rr.KEY)
        mid = str(uuid4())
        rows.insert(0,dict(message_id=mid,source_sha256='d'*64,text_excerpt=text,images=[],root_task_id=str(uuid4())))
        r.checkpoint_base[rr.CONTEXT]['input_message_id'] = mid
        r.task_id = str(uuid4())
        q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=mid,base_revision=10))
        await route(monkeypatch,text,stage,followup=(r,p,h,q,rows,True),error=error if not stage else None)
        if not stage and error:
            rr.freeze(r,q,CURRENT)
        assert bool(window.action_limit(r,q)) == (not stage)
        await check_analysis(monkeypatch,r,p,h,q,expected=int(bool(stage)))


@pytest.mark.asyncio
@pytest.mark.parametrize('related,initial,repaired,expected', [
    (True,None,'read','explain'), (True,None,'partial_read','explain'), (True,None,'resume','explain'),
    (True,'read','resume','read'), (True,'read','partial_read','partial_read'), (True,'read','explain','explain'),
    (False,None,'read','read'), (False,None,'partial_read','partial_read'),
    (False,'partial_read','read','partial_read'), (False,'read','resume','read')])
async def test_delivery_correction_cannot_expand_permission(monkeypatch,related,initial,repaired,expected):
    r,p,h,q,rows = await route(monkeypatch, WAIT, 'explain')
    rows[0]['resolution'] = r.checkpoint_base.pop(rr.KEY)
    mid = str(uuid4())
    text = '允许读取，不要生成文件。' if initial else '只帮我设计报告结构，不要生成文件。'
    if not related:
        text = '另一份新材料，只允许读取。' if expected == 'read' else '另一份新材料，只允许查看表头。'
    rows.insert(0,dict(message_id=mid,source_sha256='b'*64,text_excerpt=text,images=[],root_task_id=str(uuid4())))
    rr.context(r).update(input_message_id=mid,image_reference_version=1)
    r.task_id = str(uuid4())
    q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=mid,base_revision=9))
    await route(monkeypatch,text,initial,followup=(r,p,h,q,rows,related),correction=repaired)
    stage = window.action_limit(r,q)
    assert stage == expected
    ctx = replace(p.execution_context,action_limit=stage,feature_flags={'file_workspace_enabled':True})
    decision = ToolPolicy(build_legacy_catalog()).decide('file_search',ctx,{})
    assert (decision.outcome == 'allow') == (expected == 'read')
    await check_analysis(monkeypatch,r,p,h,q,expected=0)


@pytest.mark.asyncio
@pytest.mark.parametrize('related,stage,corrected', [
    (True,'read',False), (True,'partial_read',False), (True,'resume',False),
    (False,'read',True), (False,'read',None)])
async def test_followup_selection_in_chat(monkeypatch,related,stage,corrected):
    from services.adapters.types import ToolCallDelta, StreamChunk
    from tests.test_content_objects import run_content_loop
    r,p,h,q,rows = await route(monkeypatch,WAIT,'explain')
    rows[0]['resolution'] = r.checkpoint_base.pop(rr.KEY)
    mid = str(uuid4())
    r.task_id = str(uuid4())
    rows.insert(0,dict(message_id=mid,root_task_id=r.task_id,source_sha256='b'*64,images=[]))
    rr.context(r)['input_message_id'] = mid
    q = replace(q,task_id=r.task_id,context_anchor=SimpleNamespace(input_message_id=mid,base_revision=9))
    p.execution_context = replace(p.execution_context,task_id=r.task_id)
    rr.context(r)['image_reference_version'] = 1
    text = ('原材料' if related else '另一份材料') + {
        'read':'可以读取，不要生成文件。','partial_read':'只看表头。','resume':'确认继续。'}[stage]
    p.content_controls_available = True
    p.execution_context = replace(p.execution_context,feature_flags={
        **p.execution_context.feature_flags,'file_workspace_enabled':True})
    p.core_tools.append(build_legacy_catalog().require('file_search').to_schema())
    await route(monkeypatch,text,stage if related else None,followup=(r,p,h,q,rows,related),
                correction=None if related else stage,corrected_relation=corrected,chat=True)
    dispatched = []
    async def read(calls,*args,**kw):
        dispatched.extend(c['name'] for c in calls)
        return [(c,'资料',False,'资料') for c in calls]
    h._execute_tool_calls.side_effect = read
    seen = []
    async def model(**kw):
        names = {tool['function']['name'] for tool in kw['tools']}
        seen.append((window.action_limit(r,q),'file_search' in names))
        if len(seen) <= 2:
            assert rr.SELECT in names
            if len(seen)==2:
                assert '$.request_context.target.basis' in str(kw['messages'])
            target = dict(CURRENT,basis='active_request') if len(seen)==1 else CURRENT
            args = dict(intent='other',image_execution='not_requested',
                        request_context=dict(target=target,focus='current_request'))
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id=f'select{len(seen)}',name=rr.SELECT,
                arguments_delta=json.dumps(args))],finish_reason='tool_calls')
        elif len(seen)==3:
            assert 'target_selected' in str(kw['messages'])
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='read',name='file_search',
                arguments_delta='{}')],finish_reason='tool_calls')
        else:
            yield StreamChunk(content='已核对范围。',finish_reason='stop')
    await run_content_loop(r,p,h,q,model)
    expected = None if stage == 'resume' else stage
    assert seen[:3] == [(expected,stage != 'partial_read')]*3
    assert dispatched == ([] if stage == 'partial_read' else ['file_search'])
