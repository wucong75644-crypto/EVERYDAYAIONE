"""Original fenced SQL + sandbox host outputs; isolated OSS, real worker for workbook delivery."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import psycopg
import pytest

from core.config import get_settings
from services.file_executor import FileExecutor
from services.sandbox.executor import SandboxExecutor
from services.task_execution.contracts import TaskState,TaskError
from services.task_execution.controller import TaskController
from services.task_execution.operation_store import TaskOperationStore
from services.task_execution.reducer import finish
from services.tools import ToolCall,ToolDispatcher,ToolExecutionService
from services.tools.resource_access import ResourceAccessBoundary,ResourceRule
from tests.test_task_execution_sandbox import Kernel
from tests.test_task_execution_reach_operations import execute
from tests.test_task_execution_native_results_postgres import native_result_db,real_case
from tests.test_task_execution_operations_postgres import operation_db,task_db,composition_db,ecom_db,isolated_db,connect
from tests.test_task_execution_postgres import save
from tests.kernel_fixtures import empty_kernel_manager, kernel_dependencies, km
from tests.test_task_execution_requirement_changes_postgres import revision_db, change_db, continuation_db, children_db

ROOT=Path(__file__).parents[1]


@pytest.fixture(scope='module')
def code_db(native_result_db):
    with psycopg.connect(native_result_db) as c:c.execute((ROOT/'migrations/351_agent_task_effect_results.sql').read_text())
    yield native_result_db
    with psycopg.connect(native_result_db) as c:c.execute((ROOT/'migrations/rollback/351_agent_task_effect_results_rollback.sql').read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['ok','error','crashed','ast','missing_ack'])
async def test_original_ledger_output_import_and_resume_do_not_rerun_sandbox(code_db,monkeypatch,tmp_path,mode):
    monkeypatch.setattr(get_settings(),'file_workspace_root',str(tmp_path))
    f,state,context,runtime,handler,_,_,_,db=real_case(code_db,artifact_kind='file',capability='sandbox.code.execute')
    runtime.replay_save_sequence=0
    access=ResourceAccessBoundary((ResourceRule(('read','list'),directories=('.',)),),'native-test',True)
    context=replace(context,feature_flags={'sandbox_enabled':True},resource_access=access.as_dict())
    files=FileExecutor(str(tmp_path),context.workspace_owner_id,context.org_id)
    path=Path(files.workspace_root)/'下载/report.zip'
    kernel=Kernel(path,mode=mode if mode in {'ok','error','crashed'} else 'ok')
    sandbox=SandboxExecutor(workspace_dir=files.workspace_root,output_dir=str(path.parent),conversation_id=context.conversation_id,
        kernel_manager=kernel,managed_task=True)
    sandbox._upload_payload_files=AsyncMock()
    async def run(args):
        result=await sandbox.execute(args['code'],args.get('description',''))
        if mode=='missing_ack':result.metadata.clear()
        return result
    from services.tools.catalog import build_capability_catalog
    registry=build_capability_catalog();io=AsyncMock(side_effect=run)
    service=ToolExecutionService(registry,ToolDispatcher({('legacy','code_execute'):io}))
    store=TaskOperationStore(db,task_id=f['task'],execution_token=f['token'],turn_id=f['turn'],registry=registry)
    runtime.task_operation_store=store
    code='import subprocess' if mode=='ast' else "print('native report')"
    call=ToolCall('original-code','code_execute',{'code':code,'description':'导出报告'})
    with connect(f) as c:save(c,f,{'messages':[{'role':'system','content':'原有历史摘要'}],'opaque_context':{'keep':True},
        '_task_execution':state.model_dump(mode='json')},expected=state.revision)
    result=await execute(runtime,handler,replace(context,call_id=call.call_id),call,service)
    op=runtime.task_execution_state.operations[-1]
    assert op.status==('failed_before_dispatch' if mode=='ast' else 'uncertain' if mode in {'crashed','missing_ack'} else 'completed')
    with connect(f) as c:
        cp=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(f['task'],)).fetchone()[0]
        assert cp['opaque_context']=={'keep':True} and cp['messages'][0]['content']=='原有历史摘要'
        runtime.task_execution_state=TaskState.model_validate(cp['_task_execution'])
        assert c.execute('SELECT count(*) FROM tool_invocations WHERE task_id=%s',(f['task'],)).fetchone()[0]==1
    state=runtime.task_execution_state
    if mode in {'crashed','missing_ack'}:
        changed=ToolCall('new-code',call.name,{'code':"print('new action')"})
        with pytest.raises(TaskError,match='PREVIOUS_EXECUTION_UNCERTAIN'):
            await execute(runtime,handler,replace(context,call_id=changed.call_id),changed,service)
        assert kernel.calls==1;return
    if mode in {'error','ast'}:
        assert not state.results
        kernel.mode='ok'
        call=ToolCall('fixed-code',call.name,{'code':"print('fixed report')",'description':'修正代码'})
        result=await execute(runtime,handler,replace(context,call_id=call.call_id),call,service)
        assert result.status=='success' and runtime.task_execution_state.operations[-1].status=='completed'
        state=runtime.task_execution_state;op=state.operations[-1]
    again=ToolCall('replay-code',call.name,dict(call.arguments))
    count=kernel.calls
    replay=await execute(runtime,handler,replace(context,call_id=again.call_id),again,service)
    assert replay.execution.replayed and kernel.calls==count
    async def commit(candidate,expected):
        with connect(f) as c:return save(c,f,{**cp,'_task_execution':candidate.model_dump(mode='json')},expected=expected)
    controller=TaskController(state,owner_task_id=f['task'],commit=commit,operation_store=store,result_context=context)
    artifact=await controller.control('import_task_code_result',{'expected_revision':state.revision,'operation_id':op.id},call_id='import')
    assert artifact.result['ok'],artifact.result
    done=await controller.control('complete_task_step',{'expected_revision':controller.state.revision,'step_id':'query',
        'artifact_ids':[artifact.result['imported_artifact_id']]},call_id='complete')
    assert done.result['ok'] and finish(controller.state).status=='completed'


async def test_amount_workbook_survives_reopen_but_not_a_new_requirement(code_db, revision_db, monkeypatch, tmp_path, km):
    import asyncio
    from openpyxl import Workbook, load_workbook
    from services.conversation_commands import SafePoint
    from services.conversation_turn_runtime import ConversationTurnRuntime
    from services.tools.catalog import build_capability_catalog
    from services.skills.selection import SkillSelection
    from tests.test_skill_runtime import Source, activate, item, state as skill_state
    from tests import test_task_execution_native_results_postgres as native
    from tests.test_task_execution_postgres import task_payload
    from psycopg.types.json import Jsonb

    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    goal = '把附件按金额排序并交付表格'

    def workbook_task(f):
        payload = task_payload(f)
        payload['_task_execution']['original_goal'] = goal
        payload['_task_execution']['requirements'][0]['description'] = goal
        with psycopg.connect(code_db) as c:
            c.execute('UPDATE messages SET content=%s WHERE id=%s', (Jsonb([{'type': 'text', 'text': goal}]), f['message']))
        return payload

    monkeypatch.setattr(native, 'task_payload', workbook_task)
    f, state, context, _, handler, _, _, _, db = real_case(
        code_db, artifact_kind='file', capability='sandbox.code.execute')

    async def checkpoint(point, payload):
        with connect(f) as c:
            return save(c, f, payload, expected=payload['_task_execution_expected_revision'])

    runtime = ConversationTurnRuntime(conversation_id=f['conv'], task_id=f['task'], turn_id=f['turn'],
        cancellation_event=asyncio.Event(), replay_checkpoint_callback=checkpoint)
    runtime.task_execution_state = state
    runtime.committed_task_execution_revision = state.revision
    handler._actor_runtime = runtime
    access = ResourceAccessBoundary((ResourceRule(('read', 'list'), directories=('.',)),), 'local', True)
    context = replace(context, feature_flags={'sandbox_enabled': True, 'file_workspace_enabled': True},
                      resource_access=access.as_dict())
    root = Path(FileExecutor(str(tmp_path), context.workspace_owner_id, context.org_id).workspace_root)
    source = root / 'orders.xlsx'
    output_dir = root / '下载'
    output_dir.mkdir(exist_ok=True)
    data = [('日期', '品类', '金额'), ('2026-01-05', 'A', 10), ('2026-01-20', 'B', 20), ('2026-02-03', 'A', 30)]
    workbook = Workbook()
    for row in data:
        workbook.active.append(row)
    workbook.save(source)
    original = source.read_bytes()

    registry = build_capability_catalog()
    sandbox = SandboxExecutor(workspace_dir=str(root), output_dir=str(output_dir), managed_task=True,
                              conversation_id=context.conversation_id, kernel_manager=km)
    sandbox._upload_payload_files = AsyncMock()
    submit = AsyncMock(wraps=km.execute)
    monkeypatch.setattr(km, 'execute', submit)

    async def run(args):
        return await sandbox.execute(args['code'], args['description'])

    service = ToolExecutionService(registry, ToolDispatcher({('legacy', 'code_execute'): run}))
    store = TaskOperationStore(db, task_id=f['task'], execution_token=f['token'], turn_id=f['turn'], registry=registry)
    runtime.task_operation_store = store
    code = """import pandas as pd
rows = pd.read_excel('orders.xlsx')
rows.sort_values('金额', ascending=False).to_excel('下载/sorted-1.xlsx', index=False)
emit_file('下载/sorted-1.xlsx')
print(rows['金额'].sum())"""
    call = ToolCall('sort-v1', 'code_execute', {'code': code, 'description': goal})
    names = {'file_search', 'file_analyze', 'code_execute'}

    class Methods(Source):
        async def _load(self, c, *, restoring=False):
            self.body = '仅查找文件。' if c.skill_key == 'inspect' else '按金额降序，保留日期和品类。'
            return await super()._load(c, restoring=restoring)

    methods = Methods([item('report', tools=tuple(sorted(names))), item('inspect', tools=('file_search',))])
    skills = skill_state(methods, turn_id=str(f['turn']), platform_tool_names=names)
    await skills.initialize(selection=SkillSelection(skill_id='report', revision='v1'))
    assert (await skills.activate_required())['ok']
    runtime.skill_runtime = skills

    async def save_methods():
        await runtime.safe_point(SafePoint.AFTER_SKILL_ACTIVATION, replay_payload={
            'messages': [*skills.messages(), {'role': 'user', 'content': goal}]})

    await save_methods()
    assert (await skills.activate(activate('inspect')))['ok']
    await save_methods()
    assert '仅查找文件。' in str(skills.messages())
    limited = replace(context, authorized_tool_names=skills.effective_allowed_tool_names, call_id='limited')
    blocked = await execute(runtime, handler, limited, ToolCall('limited', call.name, call.arguments), service)
    assert blocked.decision.reason == 'outside_authorized_scope' and not blocked.execution.handler_started
    submit.assert_not_awaited()
    assert not list(output_dir.iterdir()) and not runtime.task_execution_state.operations
    assert (await skills.deactivate('{"skill_id":"inspect"}'))['ok']
    await save_methods()
    cleared = replace(context, authorized_tool_names=skills.effective_allowed_tool_names)
    assert service.policy.decide(call.name, cleared, call.arguments).outcome == 'allow'
    assert '仅查找文件。' not in str(skills.messages())
    assert skills.effective_allowed_tool_names == names and set(skills.active) == {'report'}

    async def deliver(version, step, call, expected_rows):
        before = source.read_bytes()
        ctx = replace(context, authorized_tool_names=runtime.skill_runtime.effective_allowed_tool_names,
                      call_id=call.call_id)
        first = await execute(runtime, handler, ctx, call, service)
        assert first.status == 'success' and first.receipt_id, first.raw
        await km.destroy(context.conversation_id)
        with connect(f) as c:
            cp = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (f['task'],)).fetchone()[0]
        runtime.task_execution_state = saved = TaskState.model_validate(cp['_task_execution'])
        restored = skill_state(skills.source, turn_id=str(f['turn']), platform_tool_names=names)
        await restored.initialize(cp['skill_runtime'])
        assert restored.effective_allowed_tool_names == names and set(restored.active) == {'report'}
        assert restored.manual_skill_id == 'report'
        assert '按金额降序' in str(cp['messages']) and '仅查找文件。' not in str(cp['messages'])
        runtime.skill_runtime = restored
        operation = saved.operations[-1]
        assert operation.invocation_id == call.call_id and operation.status == 'completed'
        again = ToolCall(f'resume-{version}', call.name, call.arguments)
        ctx = replace(ctx, call_id=again.call_id, authorized_tool_names=restored.effective_allowed_tool_names)
        replay = await execute(runtime, handler, ctx, again, service)
        assert replay.execution.replayed and replay.receipt_id == first.receipt_id

        async def commit(candidate, expected):
            with connect(f) as c:
                return save(c, f, {**cp, '_task_execution': candidate.model_dump(mode='json')}, expected=expected)

        controller = TaskController(saved, owner_task_id=f['task'], commit=commit, operation_store=store, result_context=ctx)
        imported = await controller.control('import_task_code_result', {
            'expected_revision': saved.revision, 'operation_id': operation.id}, call_id=f'import-{version}')
        assert imported.result['ok'], imported.result
        path = imported.result['workspace_path']
        assert path == f'下载/sorted-{version}.xlsx'
        artifact = imported.result['imported_artifact_id']
        done = await controller.control('complete_task_step', {
            'expected_revision': controller.state.revision, 'step_id': step,
            'artifact_ids': [artifact]}, call_id=f'complete-{version}')
        assert done.result['ok'] and finish(controller.state).status == 'completed'
        with connect(f) as c:
            row = c.execute('SELECT state FROM agent_task_states WHERE root_task_id=%s', (f['task'],)).fetchone()[0]
            assert c.execute('SELECT count(*) FROM tool_invocations WHERE task_id=%s', (f['task'],)).fetchone()[0] == version
        reopened = TaskState.model_validate(row)
        assert reopened.results[-1].artifact_ids == (artifact,)
        assert source.read_bytes() == before and submit.await_count == version
        assert list(load_workbook(root / path, data_only=True).active.values) == [data[0], *expected_rows]
        return reopened, artifact

    reopened, artifact = await deliver(1, 'query', call, list(reversed(data[1:])))
    workbook.active['C2'] = 50
    workbook.save(source)
    assert source.read_bytes() != original and load_workbook(source).active['C2'].value == 50
    revised = _replace_workbook_goal(f, reopened, runtime.skill_runtime)
    runtime.task_execution_state = revised
    next_controller = TaskController(revised, owner_task_id=f['task'], commit=AsyncMock(),
                                     operation_store=store, result_context=context)
    refused = await next_controller.control('complete_task_step', {
        'expected_revision': revised.revision, 'step_id': 'sort-v2', 'artifact_ids': [artifact]}, call_id='old')
    assert refused.result['code'] == 'TASK_EVIDENCE_MISSING', refused.result
    next_controller.commit.assert_not_awaited()
    submit.assert_awaited_once()
    new_call = ToolCall('sort-v2', call.name, {'code': code.replace('sorted-1', 'sorted-2'), 'description': goal})
    _, new_artifact = await deliver(2, 'sort-v2', new_call, [('2026-01-05', 'A', 50), data[3], data[2]])
    assert new_artifact != artifact


def _replace_workbook_goal(f, state, skills):
    import json
    from services.task_execution.requirement_changes import RevisionReview, candidate, evaluate, requirements_fingerprint, projection
    from services.task_execution.contracts import WorkPlan, PlanStep
    from services.task_execution.reducer import revise_plan
    from tests.test_task_execution_requirement_changes_postgres import apply
    from tests.test_task_execution_user_changes_postgres import steer, capture

    text = '改用新版 orders.xlsx，第一笔已改成50，按金额排序并交付新表格。'
    delivery = {'artifact_kind': 'file', 'minimum': 1, 'evidence': [text]}
    with connect(f) as c:
        capture(c, f, steer(c, f, text))
        events = c.execute('SELECT read_agent_task_user_change_pending(%s,%s,%s)',
                           (f['task'], f['token'], f['task'])).fetchone()[0]['events']
        cp = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (f['task'],)).fetchone()[0]
        review = RevisionReview(root_task_id=state.root_task_id, base_requirements_sha256=requirements_fingerprint(state),
            events=events, pending={'relation': 'amend', 'evidence': [text], 'proposal': {'action': 'plan',
                'applicable_method_ids': [], 'requirements': [{**delivery, 'id': 'report', 'description': text}]}})
        observation = {'relation': 'amend', 'requirements': {'action': 'plan', 'deliveries': [delivery]}, 'issues': []}
        assert evaluate(state, review, json.dumps(observation), False)[1]
        current = candidate(state, review, skills)
        proof = {**review.model_dump(mode='json'), 'observation': observation, 'base_projection': projection(state)}
        payload = {**cp, '_task_execution': current.model_dump(mode='json'), 'safe_point': 'after_tool'}
        assert apply(c, f, state, proof, payload)['outcome'] == 'saved'
        plan = WorkPlan(expected_revision=current.revision, steps=[PlanStep(id='sort-v2', title=text,
            capability='sandbox.code.execute', requirement_ids=(current.requirements[0].id,))])
        updated = revise_plan(current, plan)
        assert save(c, f, {**payload, '_task_execution': updated.model_dump(mode='json')},
                    expected=current.revision)['outcome'] == 'saved'
        return updated
