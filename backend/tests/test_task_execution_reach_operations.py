"""Real Policy/lifecycle/result payloads, deterministic native ledger double."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.agent.agent_result import AgentResult
from services.task_execution.contracts import PlanStep,TaskError,TaskState,WorkPlan
from services.task_execution.controller import TaskController
from services.task_execution.native_results import lifecycle_for
from services.task_execution.operation_store import OperationWrite
from services.task_execution.reach_operations import receipt_artifact
from services.task_execution.reducer import reserve_operation,record_operation,revise_plan,finish
from services.tools import ToolCall,ToolConfirmation,ToolContext,ToolDispatcher,ToolExecutionService
from services.tools.catalog import build_capability_catalog
from services.tools.spec import thaw
from services.tools.result import UncertainToolInvocationError
from services.tools.result_payload import encode_result
from services.tool_invocation_store import hash_tool_arguments
from tests.test_task_execution_reducer import state as base_state


class Store:
    registry=build_capability_catalog()
    def __init__(self,state,turn):self.state=state;self.turn=turn;self.payloads={};self.proof=None
    async def begin(self,state,*,step_id,effect_key,effect_version,call):
        candidate,op,action=reserve_operation(state,expected_revision=state.revision,step_id=step_id,
            capability=self.registry.require(call.name).capability,effect_key=effect_key,effect_version=effect_version,
            arguments=thaw(call.arguments),owner_task_id=state.root_task_id,invocation_id=call.call_id)
        if action=='reserve':
            op=op.model_copy(update={'owner_turn_id':self.turn,'tool_name':call.name})
            candidate=TaskState.model_validate({**candidate.model_dump(),'operations':tuple(op if v.id==op.id else v for v in candidate.operations)})
            self.state=candidate
            return OperationWrite('execute',candidate,op)
        return OperationWrite('replay' if op.id in self.payloads else 'reconcile',state,op,self.payloads.get(op.id))
    async def reach_receipt(self,state,operation_id):
        if self.proof is None:raise TaskError('TASK_WRITE_RECEIPT_UNCONFIRMED')
        return self.proof
    async def complete_invocation(self,state,*,operation_id,result,status,receipt_ref=None):
        candidate=record_operation(state,operation_id,owner_task_id=state.root_task_id,status=status,receipt_ref=receipt_ref)
        self.payloads[operation_id]=encode_result(result)
        if self.proof is not None:self.proof.update(tool_result=self.payloads[operation_id],ledger_status='succeeded' if status=='completed' else 'uncertain')
        self.state=candidate
        return OperationWrite('saved',candidate,candidate.operations[-1])


def case(*,status='success',proof=True,post=False):
    initial=base_state();org=uuid4()
    goal='在指定账号发布这份内容' if post else '提交这条评论并返回实际回执'
    state=initial.model_copy(update={'image_binding_version':3,'org_id':org,'original_goal':goal,
        'requirements':(initial.requirements[0].model_copy(update={'artifact_kind':'receipt'}),)})
    state=revise_plan(state,WorkPlan(expected_revision=state.revision,steps=(PlanStep(id='write',title='发布' if post else '提交评论',
        capability='platform.agent_reach',requirement_ids=('report',)),)))
    turn=uuid4();store=Store(state,turn)
    runtime=SimpleNamespace(task_execution_state=state,task_operation_store=store,task_id=str(state.root_task_id),
        replay_save_sequence=0,task_read_arguments=None)
    handler=SimpleNamespace(_actor_runtime=runtime,_actor_enabled=True,_actor_invocation_store=object(),
        _actor_turn_id=str(turn),_actor_execution_token=str(uuid4()))
    context=ToolContext(actor_user_id=str(state.actor_user_id),workspace_owner_id=state.execution_identity.workspace_owner_id,
        org_id=str(org),context_scope='user',personal_context_allowed=True,agent_domain='general',permission_mode='ask',
        execution_mode='interactive',task_id=str(state.root_task_id),conversation_id=str(state.conversation_id),
        call_id='original-write',confirmation_available=True,feature_flags={'agent_reach_enabled':True})
    call=ToolCall('original-write','agent_reach',{'task':'提交评论','platform':'twitter','action':'create_comment',
        'content':'最终评论内容','url':'https://x.com/i/status/123','connection_id':str(uuid4())})
    receipt={'action':'create_comment','remote_id':'remote-1','target':call.arguments['url']}
    if proof:store.proof={'native_id':str(uuid4()),'connection_id':call.arguments['connection_id'],'platform':'twitter',
        'state':'succeeded','receipt':receipt,'task_id':str(state.root_task_id),'turn_id':str(turn),
        'tool_call_id':call.call_id,'args_hash':hash_tool_arguments(dict(call.arguments))}
    io=AsyncMock(return_value=AgentResult('平台返回',status=status,metadata={'platform':'twitter','receipt':receipt}))
    service=ToolExecutionService(store.registry,ToolDispatcher({('legacy','agent_reach'):io}))
    return runtime,handler,context,call,service,io,store


async def execute(runtime,handler,context,call,service,*,approved=True,confirmation=None):
    lifecycle=lifecycle_for(handler,context,service.registry,call.name)
    decision=service.policy.decide(call.name,context,call.arguments)
    if decision.outcome!='deny':
        reused=await lifecycle.replay(call,context,decision)
        if reused is not None:return reused
    if confirmation is None and approved and decision.outcome == 'require_confirmation':
        confirmation = ToolConfirmation(decision.confirmation_binding, 'approved')
    return await service.execute(call,context,confirmation=confirmation,before_dispatch=lifecycle.begin,on_result=lifecycle.complete)


@pytest.mark.asyncio
async def test_native_confirmation_precedes_reservation_and_policy_denial_does_not_dispatch():
    runtime,handler,context,call,service,io,store=case()
    result=await execute(runtime,handler,context,call,service,approved=False)
    assert result.status!='success' and not runtime.task_execution_state.operations
    await execute(runtime,handler,replace(context,permission_mode='plan'),call,service)
    assert not runtime.task_execution_state.operations;io.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_receipt_completes_operation_and_new_call_id_replays_without_another_send():
    runtime,handler,context,call,service,io,store=case()
    await execute(runtime,handler,context,call,service)
    state=runtime.task_execution_state;op=state.operations[-1]
    assert op.status=='completed'
    new=ToolCall('new-id',call.name,dict(call.arguments))
    replay=await lifecycle_for(handler,context,service.registry,new.name).replay(new,context,service.policy.decide(new.name,context,new.arguments))
    assert replay.execution.replayed;io.assert_awaited_once()
    controller=TaskController(state,owner_task_id=state.root_task_id,commit=AsyncMock(return_value={'outcome':'saved'}),operation_store=store)
    imported=await controller.control('import_task_receipt',{'expected_revision':state.revision,'operation_id':op.id},call_id='import')
    assert imported.result['ok'],imported.result
    completed=await controller.control('complete_task_step',{'expected_revision':controller.state.revision,'step_id':'write',
        'artifact_ids':[imported.result['imported_artifact_id']]},call_id='complete')
    assert completed.result['ok'] and finish(controller.state).status=='completed'


@pytest.mark.asyncio
@pytest.mark.parametrize('status,proof',[('error',True),('partial',True),('success',False)])
async def test_failed_partial_or_missing_native_receipt_never_grants_a_second_dispatch(status,proof):
    runtime,handler,context,call,service,io,store=case(status=status,proof=proof)
    await execute(runtime,handler,context,call,service)
    assert runtime.task_execution_state.operations[-1].status=='uncertain'
    new=ToolCall('new-id',call.name,dict(call.arguments))
    with pytest.raises(UncertainToolInvocationError):
        await lifecycle_for(handler,context,service.registry,new.name).replay(new,context,service.policy.decide(new.name,context,new.arguments))
    io.assert_awaited_once()


@pytest.mark.asyncio
async def test_changed_payload_cannot_use_new_call_id_for_same_original_receipt_obligation():
    runtime,handler,context,call,service,io,store=case()
    await execute(runtime,handler,context,call,service)
    new=ToolCall('new-id',call.name,{**dict(call.arguments),'content':'改写后的另一条评论'})
    with pytest.raises(TaskError,match='ARGUMENTS_CHANGED'):
        await lifecycle_for(handler,context,service.registry,new.name).replay(new,context,service.policy.decide(new.name,context,new.arguments))
    io.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_only_cannot_create_an_unrecorded_write_operation():
    runtime,handler,context,call,service,io,store=case()
    lifecycle=lifecycle_for(handler,context,service.registry,call.name,recovery_only=True)
    with pytest.raises(UncertainToolInvocationError,match='RECOVERY_UNRECORDED_EFFECT'):
        await lifecycle.replay(call,context,service.policy.decide(call.name,context,call.arguments))
    assert runtime.task_execution_state.operations==();io.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('damage',['native_state','receipt','actor','args','turn'])
async def test_receipt_import_rejects_changed_native_or_original_invocation_facts(damage):
    runtime,handler,context,call,service,io,store=case()
    await execute(runtime,handler,context,call,service)
    state=runtime.task_execution_state;proof=store.proof
    if damage=='native_state':proof['state']='uncertain'
    if damage=='receipt':proof['receipt']={**proof['receipt'],'remote_id':'different'}
    if damage=='actor':proof['tool_result']['tool_result']['audit']['actor_user_id']=str(uuid4())
    if damage=='args':proof['args_hash']='0'*64
    if damage=='turn':proof['turn_id']=str(uuid4())
    with pytest.raises(TaskError,match='UNCONFIRMED'):
        receipt_artifact(state,state.operations[-1],proof,owner_task_id=state.root_task_id)


@pytest.mark.parametrize('reply_lost', [False, True])
async def test_post_binding_and_replay_at_cli_boundary(monkeypatch, reply_lost):
    """Exercise the native handler and adapter. Only storage and CLI are local doubles."""
    from core.config import get_settings
    from services.agent.agent_reach import handler as reach
    from services.agent.tool_executor import ToolExecutor

    runtime, handler, ctx, original, _, _, store = case(proof=False, post=True)
    account = original.arguments['connection_id']
    args = dict(task='在指定账号发布这份内容', platform='twitter', action='create_post',
                connection_id=account, content='原稿')
    call = ToolCall(ctx.call_id, original.name, args)
    settings = get_settings()
    monkeypatch.setattr(settings, 'agent_reach_enabled', True)
    monkeypatch.setattr(settings, 'agent_reach_platforms', 'twitter')
    monkeypatch.setattr(settings, 'agent_reach_write_actions', 'twitter:create_post')
    monkeypatch.setattr(settings, 'social_ops_enabled', False)
    received = []
    reservations = []
    native = str(uuid4())

    class Ledger:
        def load(self, key, platform, *, write):
            assert (key, platform, write) == (account, 'twitter', True)
            return dict(account_id=account, credential_version=1, secret=dict(auth_token='fixture', ct0='fixture'))

        def reserve(self, key, connection, digest, *, native_owner):
            assert key == call.call_id and native_owner['task_id'] == ctx.task_id
            reservations.append(key)
            return native, None

        def settle(self, key, state, receipt):
            assert key == native
            store.proof = dict(native_id=key, connection_id=account, platform='twitter', state=state,
                               receipt=receipt, task_id=ctx.task_id, turn_id=str(store.turn),
                               tool_call_id=call.call_id, args_hash=hash_tool_arguments(args))

    async def receive(self, binary, argv, **options):
        assert binary == 'twitter'
        if argv == ['whoami', '--json']:
            return {'ok': True, 'data': {'user': {'id': account}}}
        received.append(argv)
        if reply_lost:
            raise OSError('reply lost after receipt')
        return {'success': True, 'id': '123'}

    monkeypatch.setattr(reach, 'Connections', lambda pool, scope: Ledger())
    monkeypatch.setattr(reach.ToolRunner, 'run', receive)
    db = SimpleNamespace(pool=None, rpc=lambda name, params: SimpleNamespace(
        execute=lambda: SimpleNamespace(data={'outcome': 'ready'})))
    host = ToolExecutor(db, ctx.actor_user_id, ctx.conversation_id, org_id=ctx.org_id,
                        task_id=ctx.task_id, image_execution_token=handler._actor_execution_token)
    host._task_execution_state = runtime.task_execution_state
    service = ToolExecutionService(store.registry, ToolDispatcher({('legacy', call.name): host._agent_reach}))
    decision = service.policy.decide(call.name, ctx, args)
    assert decision.outcome == 'require_confirmation'
    approval = ToolConfirmation(decision.confirmation_binding, 'approved')

    async def submit(request, answer, context=ctx):
        return await execute(runtime, handler, context, request, service, confirmation=answer)

    for mode in ('preflight', 'scheduled'):
        assert (await submit(call, approval, replace(ctx, execution_mode=mode))).status != 'success'
    for status in ('unconfirmed', 'expired', 'rejected'):
        answer = ToolConfirmation(decision.confirmation_binding, status)
        assert service.policy.decide(call.name, ctx, args, confirmation=answer).reason == 'confirmation_' + status
        assert (await submit(call, answer)).status != 'success'
    for change in (dict(content='修改稿'), dict(connection_id=str(uuid4()))):
        altered = ToolCall(call.call_id, call.name, {**args, **change})
        assert service.policy.decide(call.name, ctx, altered.arguments,
                                     confirmation=approval).reason == 'confirmation_binding_mismatch'
        assert (await submit(altered, approval)).status != 'success'
    assert not received and not reservations and not runtime.task_execution_state.operations
    result = await submit(call, approval)
    assert received == [['post', '--json', '--', '原稿']]
    assert len(runtime.task_execution_state.operations) == 1
    if reply_lost:
        assert result.status != 'success' and store.proof['state'] == 'uncertain'
        with pytest.raises(UncertainToolInvocationError):
            await submit(call, approval)
    else:
        assert result.status == 'success' and store.proof['receipt']['account_id'] == account
        assert (await submit(call, approval)).execution.replayed
    assert reservations == [call.call_id] and len(received) == 1


@pytest.mark.parametrize('mode', ['ask', 'auto'])
async def test_upload_approval_binds_late_media_visibility_and_category(mode):
    _, _, ctx, original, service, io, _ = case()
    ctx = replace(ctx, permission_mode=mode)
    video = dict(name='clip.mp4', role='video', resource_ref='fref1_original')
    args = dict(task='上传', platform='youtube', action='upload_video',
                connection_id=original.arguments['connection_id'], title='原稿',
                media=[video], visibility='private', category_id=22)
    decision = service.policy.decide(original.name, ctx, args)
    assert decision.outcome == 'require_confirmation'
    approval = ToolConfirmation(decision.confirmation_binding, 'approved')
    for change in (dict(media=[dict(video, resource_ref='fref1_new')]),
                   dict(visibility='public'), dict(category_id=1)):
        request = ToolCall(ctx.call_id, original.name, {**args, **change})
        assert service.policy.decide(request.name, ctx, request.arguments,
                                     confirmation=approval).reason == 'confirmation_binding_mismatch'
        assert (await service.execute(request, ctx, confirmation=approval)).status != 'success'
    revoked = replace(ctx, authorized_tool_names=frozenset())
    assert service.policy.decide(original.name, revoked, args, confirmation=approval).outcome == 'deny'
    io.assert_not_awaited()
    restored = ToolCall(ctx.call_id, original.name, dict(reversed(list(args.items()))))
    assert service.policy.decide(restored.name, ctx, restored.arguments, confirmation=approval).outcome == 'allow'

@pytest.mark.asyncio
async def test_like_requires_explicit_boolean_and_only_like_needs_safe_write_record():
    runtime,handler,ctx,call,svc,io,store=case()
    args=dict(call.arguments,action='set_like')
    args.pop('content')
    for extra in ({}, {'liked':None}, {'liked':1}, {'liked':0}, {'liked':'false'}):
        bad=ToolCall(call.call_id,call.name,{**args,**extra})
        result=await execute(runtime,handler,ctx,bad,svc)
        assert result.decision.reason=='invalid_agent_reach_arguments'
        assert not result.execution.handler_started
    assert not runtime.task_execution_state.operations
    io.assert_not_awaited()
    for target in (False,True):
        decision=svc.policy.decide(call.name,ctx,dict(args,liked=target))
        assert (decision.risk_level,decision.replay_requirement,decision.outcome)==('safe','record_required','allow')
        for mode in ('scheduled','preflight'):
            assert svc.policy.decide(call.name,replace(ctx,execution_mode=mode),dict(args,liked=target)).outcome=='deny'
    read=svc.policy.decide(call.name,ctx,dict(args,action='read'))
    assert read.operation=='read' and read.replay_requirement!='record_required'


@pytest.mark.parametrize('bad',[True,0,None,'false'])
def test_like_receipt_must_match_explicit_boolean(bad):
    from services.task_execution.reach_operations import validate_receipt
    _,_,_,original,_,_,store=case()
    call=ToolCall(original.call_id,original.name,dict(original.arguments,action='set_like',liked=False))
    receipt=dict(action='set_like',target=call.arguments['url'],liked=bad)
    with pytest.raises(TaskError,match='UNCONFIRMED'):
        validate_receipt(dict(store.proof,receipt=receipt),call=call)
