"""06: isolated payload/rollback drills and actual Actor/ToolLoop entrypoints."""
import asyncio
import ast
import json
import subprocess
import threading
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from core.config import get_settings
from services.agent.agent_result import AgentResult
from services.agent.loop_hooks import ToolAuditHook
from services.agent.tool_audit import record_tool_audit
from services.agent.tool_output import OutputFormat, FileRef, ColumnMeta
from services.agent.tool_result_cache import ToolResultCache
from services.handlers.chat_tool_mixin import ChatToolMixin
from services.tool_invocation_store import serialize_tool_result, deserialize_tool_result, hash_tool_arguments
from services.tools import ToolCall, ToolResult
from services.tools.result_payload import encode_result, restore_result, ToolPayloadError, MAX_STRING, MAX_BYTES
from tests.test_tool_production_integration import setup, tc, actor_harness, InvocationStore, loop_for, invoke
from tests.test_tool_result_consumption import sample, CASES, normalize
from tests.tool_runtime_support import MockHandlerExecutor

BASE = 'cdba58f9018ff45be2ebde0b802471ca634d8727'


def test_writer_rollout_default_and_explicit_rollback(monkeypatch):
    from core.config import Settings
    monkeypatch.delenv('TOOL_RESULT_PAYLOAD_WRITE_VERSION', raising=False)
    assert Settings(_env_file=None).tool_result_payload_write_version == 1
    monkeypatch.setenv('TOOL_RESULT_PAYLOAD_WRITE_VERSION', '0')
    assert Settings(_env_file=None).tool_result_payload_write_version == 0


def envelope(raw):
    executor = MockHandlerExecutor(agent_domain='general', task_id='task1')
    call = ToolCall('call', 'generate_image', {'prompt': 'fixture'})
    context = executor.tool_runtime.context(call.call_id)
    decision = executor.tool_runtime.policy.decide(call.name, context, call.arguments)
    return ToolResult.wrap(raw, call=call, context=context, decision=decision), (call, context, decision)


def restore(payload, binding):
    call, context, decision = binding
    return restore_result(json.loads(json.dumps(payload)), call=call, context=context, decision=decision)


def old_function(name):
    source = subprocess.check_output(['git', 'show', f'{BASE}:backend/services/tool_invocation_store.py'], text=True)
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name)
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {'Any': object, 'json': json}
    exec(compile(module, f'{BASE}:{name}', 'exec'), namespace)
    return namespace[name]


@pytest.mark.parametrize('case', CASES)
async def test_new_write_new_read_all_projections_and_artifacts(setup, case):
    _, root = setup
    _, raw = sample(case, root)
    if isinstance(raw, AgentResult):
        raw.tokens_used = 29; raw.thinking_text = '保留思考'
        raw.confidence = .6; raw.insights = ['结论']; raw.follow_up = ['后续']
        raw.metadata.update(retryable=False, retry_context={'prompt': 'fixture', 'attempt': 2}, title='审计标题')
    result, binding = envelope(raw)
    result = result.with_model_content('tool_loop', 'staged model view', truncated=True)
    recovered = restore(encode_result(result), binding)
    for consumer in ('chat', 'tool_loop'):
        assert recovered.model_content(consumer) == result.model_content(consumer)
        assert recovered.collect_payloads(consumer) == result.collect_payloads(consumer)
    assert recovered.display == result.display
    assert recovered.artifacts == result.artifacts
    assert recovered.model_image_blocks == result.model_image_blocks
    assert recovered.error == result.error
    assert recovered.agent_context == result.agent_context
    assert recovered.metadata == result.metadata
    assert recovered.execution == result.execution
    assert recovered.audit['origin']['tool_call_id'] == 'call'
    assert recovered.audit['origin']['args_hash'] == hash_tool_arguments({'prompt': 'fixture'})
    assert 'args' not in encode_result(result)['tool_result']['audit']


@pytest.mark.parametrize('payload', [
    {'kind': 'agent_result', 'summary': '旧失败', 'status': 'error', 'error_message': 'bad', 'emit_payloads': [{'kind': 'image', 'failed': True}]},
    {'kind': 'agent_result', 'summary': 'old'},
    {'kind': 'scalar', 'value': 'legacy'}, {'kind': 'json', 'value': {'old': True}},
    {'kind': 'scalar', 'value': 3}, None,
])
def test_legacy_payload_defaults_do_not_invent_history(payload):
    _, binding = envelope('binding')
    recovered = restore(payload, binding)
    old = old_function('deserialize_tool_result')(payload)
    if isinstance(old, AgentResult):
        assert recovered.raw.summary == old.summary
        assert recovered.status == (old.status if payload.get("status") else "unknown")
        assert recovered.raw.emit_payloads == old.emit_payloads
        assert recovered.agent_context['tokens_used'] == 0 and recovered.agent_context['thinking_text'] == ''
        assert recovered.error is None or recovered.error.retryable is None
        assert recovered.metadata == {}
    else:
        assert recovered.raw == (old if isinstance(old, str) else str(old))
    assert 'origin' not in recovered.audit and 'payload_version' not in recovered.audit
    call,context,decision=binding
    assert 'origin' not in recovered.reused(call=call,context=context,decision=decision,replayed=True).audit


@pytest.mark.parametrize('status', ['success', 'error', 'timeout', 'partial'])
def test_cross_version_rollback_shell_and_information_limits(tmp_path, monkeypatch, status):
    raw = AgentResult('结果', status=status, error_message='业务错误', tokens_used=31, thinking_text='thinking',
                      metadata={'retryable': False}, emit_payloads=[{'kind':'file','url':'https://example.test/a.csv'}])
    result, binding = envelope(raw)
    monkeypatch.setattr(get_settings(), 'tool_result_payload_write_version', 0)
    assert serialize_tool_result(result) == old_function('serialize_tool_result')(raw)
    monkeypatch.setattr(get_settings(), 'tool_result_payload_write_version', 1)
    payload = serialize_tool_result(result)
    target = tmp_path / 'isolated-ledger.json'; target.write_text(json.dumps(payload))
    recovered = old_function('deserialize_tool_result')(json.loads(target.read_text()))
    assert recovered.status == status and recovered.summary == raw.summary
    assert recovered.error_message == raw.error_message and recovered.emit_payloads == raw.emit_payloads
    # cdba58f9 is readable but lossy. Only the compatible reader release provides
    # full rollback; reverting its write flag does not remove its read support.
    assert recovered.tokens_used == 0 and recovered.thinking_text == '' and recovered.metadata == {}
    monkeypatch.setattr(get_settings(), 'tool_result_payload_write_version', 0)
    full = restore(json.loads(target.read_text()), binding)
    assert full.agent_context == result.agent_context and full.error == result.error
    assert serialize_tool_result(full).get('tool_result') is None


def test_safe_metadata_normalization_and_omission_without_repr():
    class Handle:
        def __repr__(self): raise AssertionError('never repr a handle')
    raw = AgentResult('ok', metadata={'db': Handle(), 'lock': threading.Lock(), 'exception': RuntimeError('secret'),
        'count': Decimal('1.25'), 'at': datetime(2026,9,11,tzinfo=timezone.utc), 'id': UUID(int=1),
        'retry_context': {'attempt': 1}})
    result, binding = envelope(raw)
    payload = encode_result(result); recovered = restore(payload, binding)
    assert set(payload['tool_result']['omitted_metadata']) == {'$.raw.metadata.db','$.raw.metadata.lock','$.raw.metadata.exception'}
    assert recovered.metadata == {'count': 1.25, 'at': '2026-09-11T00:00:00+00:00', 'id': str(UUID(int=1)), 'retry_context': {'attempt': 1}}
    assert all(word not in json.dumps(payload) for word in ('secret', 'object at', 'ToolContext'))


@pytest.mark.parametrize('case', ['text', 'rows', 'total', 'depth', 'retry_object', 'artifact_object', 'nan'])
def test_unsafe_or_oversized_payload_explicitly_rejected(case):
    raw = AgentResult('ok')
    if case == 'text': raw.summary = 'x' * (MAX_STRING + 1)
    if case == 'rows': raw.data = [{'n':i} for i in range(201)]
    if case == 'total': raw.emit_payloads = [{'kind':'diagram','source':'x'*MAX_STRING} for _ in range(5)]
    if case == 'depth':
        value = {}; raw.metadata = value
        for _ in range(20): value['next'] = {}; value = value['next']
    if case == 'retry_object': raw.metadata = {'retry_context': {'db': object()}}
    if case == 'artifact_object': raw.emit_payloads = [{'kind':'image','db': object()}]
    if case == 'nan': raw.confidence = float('nan')
    with pytest.raises(ToolPayloadError): encode_result(envelope(raw)[0])


@pytest.mark.parametrize('version', [2, True, None, '1'])
def test_unknown_version_is_not_downgraded_to_shell_success(version):
    result, binding = envelope('ok'); payload = encode_result(result)
    payload['tool_result']['version'] = version
    with pytest.raises(ToolPayloadError): restore(payload, binding)


class LocalLedger(InvocationStore):
    def begin(self, **kwargs):
        outcome = super().begin(**kwargs)
        if outcome['outcome'] == 'execute':
            self.row = {'tool_name': kwargs['tool_name'], 'args_hash': kwargs['args_hash'], 'status': 'running'}
        return outcome

    def complete(self, **kwargs):
        super().complete(**kwargs)
        self.row = {'tool_name':'generate_image', 'args_hash':hash_tool_arguments({'prompt':'fixture'}),
                    'status':kwargs['status'], 'result':json.loads(json.dumps(kwargs['result']))}


@pytest.mark.parametrize('failure', [False, True])
async def test_actor_completed_roundtrip_handler_zero_extra_and_current_audit(setup, monkeypatch, failure):
    monkeypatch.setattr(get_settings(), 'tool_result_payload_write_version', 1)
    store = LocalLedger(); host = actor_harness(store)
    raw = AgentResult('业务失败' if failure else '完成', status='error' if failure else 'success', error_message='bad' if failure else '',
        tokens_used=33, thinking_text='思考', metadata={'retryable':False,'retry_context':{'prompt':'fixture'}},
        emit_payloads=[{'kind':'image','failed':failure,'url':'https://example.test/a.png','retry_context':{'prompt':'fixture'}}])
    executor = MockHandlerExecutor(agent_domain='general', task_id='task1'); executor.handler.return_value = raw
    outputs = []
    for _ in range(2):
        outputs += await invoke('chat', executor, [tc('generate_image',{'prompt':'fixture'})], monkeypatch, host)
    assert executor.handler.await_count == 1 and len(store.completed) == 1
    assert store.row['status'] == 'succeeded'
    assert outputs[1].status == outputs[0].status and outputs[1].is_failure == failure
    assert outputs[1].execution.replayed and outputs[1].execution.attempts == 0
    assert outputs[1].error == outputs[0].error and outputs[1].artifacts == outputs[0].artifacts
    assert outputs[1].agent_context == outputs[0].agent_context
    assert host._erp_agent_tokens == 33
    assert host._emit_tool_audit.call_count == 2
    normal, replay = host._emit_tool_audit.call_args_list
    assert normal.args[9] == replay.args[9] == raw.status
    assert normal.kwargs['execution']['chargeable_tokens'] == 33
    assert replay.kwargs['execution']['chargeable_tokens'] == 0 and replay.kwargs['execution']['replayed']
    assert not replay.kwargs['is_cached']


@pytest.mark.parametrize('state', ['uncertain','running','in_progress'])
async def test_actor_unknown_effects_do_not_retry(setup, state):
    store = LocalLedger(row={'tool_name':'generate_image','args_hash':hash_tool_arguments({'prompt':'fixture'}),'status':state})
    host = actor_harness(store); executor = MockHandlerExecutor(agent_domain='general',task_id='task1')
    for _ in range(2):
        out = await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
        assert out[1].execution.status == 'uncertain' and out[1].is_failure and not out[1].error.safe_to_retry
    executor.handler.assert_not_awaited(); assert not store.completed and 'begin' not in store.trace


async def test_policy_denial_before_any_cache_ledger_payload_read(setup):
    store = LocalLedger(); host = actor_harness(store)
    executor = MockHandlerExecutor(agent_domain='general',permission_mode='plan',task_id='task1')
    cache = Mock(); cache.get.side_effect = AssertionError('unauthorized read')
    from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
    out = await executor.tool_runtime.execute('generate_image',{'prompt':'fixture'},cache=cache,
            lifecycle=ActorToolLifecycle(host,executor.tool_runtime.context()))
    assert out.status == 'denied' and out.execution.status == 'not_started'
    assert not store.trace and not store.completed; cache.get.assert_not_called(); executor.handler.assert_not_awaited()
    out = await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
    assert host._emit_tool_audit.call_args.args[9] == 'denied' and out[1].execution.status == 'not_started'


@pytest.mark.parametrize('artifact', ['file_ref','emit'])
async def test_new_replay_resource_escape_rejected_before_rehydrate_or_handler(setup, monkeypatch, artifact):
    _,root = setup; raw = AgentResult('completed')
    if artifact == 'emit': raw.emit_payloads = [{'kind':'file','workspace_path':'../u2/private.csv'}]
    else: raw.file_ref = FileRef(str(root/'org/o1/u2/private.parquet'),'private.parquet','parquet',1,1,[])
    payload = encode_result(envelope(raw)[0])
    store = LocalLedger(row={'tool_name':'generate_image','args_hash':hash_tool_arguments({'prompt':'fixture'}),'status':'succeeded','result':payload})
    host = actor_harness(store); executor = MockHandlerExecutor(agent_domain='general',task_id='task1')
    decode = Mock(side_effect=AssertionError('rehydrate before resource check'))
    monkeypatch.setattr('services.tools.result_payload.decode_raw',decode)
    out = await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
    assert out[1].is_failure and out[1].error.kind == 'replay_resource_scope_mismatch'
    assert '工作区范围' in out[3]
    decode.assert_not_called(); executor.handler.assert_not_awaited()


@pytest.mark.parametrize('status', ['success','empty','error','timeout','partial','rejected'])
async def test_cache_snapshot_only_for_complete_results(setup,status):
    executor = MockHandlerExecutor(agent_domain='general'); cache = ToolResultCache()
    raw = AgentResult('result',status=status,error_message='bad',tokens_used=12,thinking_text='trace',metadata={'retryable':False})
    executor.handler.return_value = raw
    first = await executor.tool_runtime.execute('social_crawler',{'file':'overview'},call_id='a',cache=cache)
    reusable = status in ('success', 'empty')
    if reusable:
        raw.summary = 'mutated after caching'
    second = await executor.tool_runtime.execute('social_crawler',{'file':'overview'},call_id='b',cache=cache)
    assert second.raw.summary == 'result' and second.status == status
    assert second.error == first.error and second.execution.cached == reusable
    assert second.chargeable_tokens == (0 if reusable else 12)
    assert second.agent_context['tokens_used'] == 12 and second.agent_context['thinking_text'] == 'trace'
    assert second.audit['tool_call_id'] == 'b'
    assert executor.handler.await_count == (1 if reusable else 2)


async def test_cache_scope_isolation_and_permission_revocation(setup):
    cache = ToolResultCache()
    a = MockHandlerExecutor(user_id='u1',agent_domain='general'); b = MockHandlerExecutor(user_id='u2',agent_domain='general')
    a.handler.return_value = AgentResult('u1'); b.handler.return_value = AgentResult('u2')
    await a.tool_runtime.execute('social_crawler',{'file':'overview'},call_id='a',cache=cache)
    out = await b.tool_runtime.execute('social_crawler',{'file':'overview'},call_id='b',cache=cache)
    assert out.raw.summary == 'u2' and not out.execution.cached
    a.db.active = False
    read = Mock(wraps=cache.get); cache.get = read
    denied = await a.tool_runtime.execute('social_crawler',{'file':'overview'},call_id='c',cache=cache)
    assert denied.is_failure; read.assert_not_called()


@pytest.mark.parametrize('failure', ['cache_read','cache_write','audit_dispatch','audit_db','display','completion','payload'])
async def test_failures_observable_and_never_redo_business(setup, monkeypatch, failure):
    monkeypatch.setattr(get_settings(),'tool_result_payload_write_version',1)
    from loguru import logger
    logs=[]; sink=logger.add(lambda msg:logs.append(str(msg)))
    try:
        executor = MockHandlerExecutor(agent_domain='general',task_id='task1')
        executor.handler.return_value = AgentResult('x'*(MAX_STRING+1) if failure=='payload' else 'ok')
        if failure.startswith('cache'):
            cache=Mock(get=Mock(return_value=None),put=Mock())
            getattr(cache,'get' if failure=='cache_read' else 'put').side_effect=RuntimeError('offline')
            out=await executor.tool_runtime.execute('social_crawler',{'file':'overview'},cache=cache)
            assert executor.handler.await_count==(0 if failure=='cache_read' else 1)
            assert out.is_failure==(failure=='cache_read')
        else:
            store=LocalLedger();host=actor_harness(store)
            if failure=='completion': store.complete=Mock(side_effect=RuntimeError('offline'))
            if failure=='audit_dispatch': host._emit_tool_audit.side_effect=RuntimeError('offline')
            if failure=='audit_db':
                host.db=Mock();host.db.table.side_effect=RuntimeError('offline')
                host._emit_tool_audit=lambda *a,**kw:ChatToolMixin._emit_tool_audit(host,*a,**kw)
            if failure=='display': host._execution_sink=SimpleNamespace(on_tool_result=AsyncMock(side_effect=ConnectionError('offline')))
            operation=host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
            if failure=='display':
                with pytest.raises(ConnectionError): await operation
                host._execution_sink=None
                replay=await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
                assert replay[1].execution.replayed
            else: await operation
            assert executor.handler.await_count==1
            if failure in ('payload','completion'):
                assert not store.completed and store.row['status']=='running'
                restarted=MockHandlerExecutor(agent_domain='general',task_id='task1')
                out=await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),restarted,'task1','c1','m1','u1',1)
                assert out[1].execution.status=='uncertain'
                restarted.handler.assert_not_awaited()
        await asyncio.sleep(.03)
        assert any('failed' in line.lower() for line in logs),logs
    finally: logger.remove(sink)


@pytest.mark.parametrize('status', ['success', 'error'])
async def test_loop_audit_once_per_consumption_and_model_tokens_once_per_turn(setup,monkeypatch,status):
    executor=MockHandlerExecutor(agent_domain='general');executor.handler.return_value=AgentResult(status,status=status,error_message='bad',tokens_used=23)
    loop,ctx=loop_for(executor);loop.hooks=[ToolAuditHook()]
    entries=[]
    async def record(db,entry): entries.append(entry)
    monkeypatch.setattr('services.agent.tool_audit.record_tool_audit',record)
    for suffix in ('a','b'):
        await loop._execute_tools([tc('social_crawler',{'platform':'dy','keywords':'overview'},suffix),tc('social_crawler',{'platform':'dy','keywords':'external info'},suffix+'2')],[], '',ctx,
                                  turn_prompt_tokens=7,turn_completion_tokens=3)
    await asyncio.sleep(0)
    hit = status == 'success'
    assert len(entries)==4 and executor.handler.await_count == (2 if hit else 4)
    assert [e.status for e in entries]==[status]*4
    assert [e.is_cached for e in entries]==[False,False,hit,hit]
    assert sum(e.prompt_tokens for e in entries)==14 and sum(e.completion_tokens for e in entries)==6
    assert sum(e.execution['chargeable_tokens'] for e in entries) == (46 if hit else 92)


async def test_cancellation_payload_remains_cancelled_and_actor_does_not_complete(setup,monkeypatch):
    result,binding=envelope('unused');call,context,decision=binding
    result=ToolResult.from_exception(asyncio.CancelledError(),call=call,context=context,decision=decision,handler_started=True)
    recovered=restore(encode_result(result),binding)
    assert recovered.execution.cancelled and recovered.is_failure
    with pytest.raises(asyncio.CancelledError): recovered.model_content('chat')
    store=LocalLedger();host=actor_harness(store);executor=MockHandlerExecutor(agent_domain='general',task_id='task1')
    executor.handler.side_effect=asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
    assert not store.completed and executor.handler.await_count==1
    host._emit_tool_audit.assert_not_called()


async def test_actual_audit_writer_preserves_database_contract_and_replay_log(setup, monkeypatch):
    from loguru import logger
    monkeypatch.setattr(get_settings(),'tool_result_payload_write_version',1)
    rows=[];logs=[];done=asyncio.Event()
    loop=asyncio.get_running_loop()
    class DB:
        def table(self,name): assert name=='tool_audit_log';return self
        def insert(self,row,returning=False):
            assert returning is False; rows.append(row);return self
        def execute(self):
            if len(rows)==3: loop.call_soon_threadsafe(done.set)
    store=LocalLedger();host=actor_harness(store);host.db=DB()
    host._emit_tool_audit=lambda *a,**kw:ChatToolMixin._emit_tool_audit(host,*a,**kw)
    executor=MockHandlerExecutor(agent_domain='general',task_id='task1')
    executor.handler.return_value=AgentResult('失败',status='error',error_message='bad',tokens_used=13)
    sink=logger.add(lambda m:logs.append(m.record))
    try:
        for _ in range(2):
            await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'}),executor,'task1','c1','m1','u1',1)
        executor.permission_mode='plan'
        await host._execute_single_tool(tc('generate_image',{'prompt':'fixture'},'denied'),executor,'task1','c1','m1','u1',1)
        await asyncio.wait_for(done.wait(),1)
        assert [r['status'] for r in rows]==['error','error','denied']
        assert all(r['user_id']=='u1' and r['conversation_id']=='c1' and r['task_id']=='task1' for r in rows)
        assert all('execution' not in r for r in rows)  # no undeployed DB columns
        events=[r['extra']['tool_execution'] for r in logs if 'tool_execution' in r['extra']]
        assert len(events)==3 and events[1]['replayed'] and events[2]['status']=='not_started'
        assert [e['chargeable_tokens'] for e in events]==[13,0,0]
        assert executor.handler.await_count==1 and len(store.completed)==1
    finally: logger.remove(sink)


def test_file_ref_all_fields_and_database_cell_types(tmp_path):
    cols=[ColumnMeta('qty','numeric','数量')]
    ref=FileRef(str(tmp_path/'report.parquet'),'report.parquet','parquet',300,800,cols,
        preview='qty=2',created_at=123.,id='artifact-id',mime_type='application/x-parquet',
        created_by='erp_agent',ttl_seconds=172800,derived_from=('input-a','input-b'))
    raw=AgentResult('file',format=OutputFormat.FILE_REF,file_ref=ref,columns=cols,source='erp_agent')
    original,binding=envelope(raw);recovered=restore(encode_result(original),binding)
    assert recovered.raw.file_ref==ref
    raw=AgentResult('table',format=OutputFormat.TABLE,columns=cols,data=[{'qty':Decimal('2.5'),'id':UUID(int=2),'at':datetime(2026,9,11)}])
    original,binding=envelope(raw);recovered=restore(encode_result(original),binding)
    assert recovered.model_content('chat')==original.model_content('chat')
    assert recovered.model_content('tool_loop')==original.model_content('tool_loop')


async def test_loop_delivery_failure_still_audits_completed_calls_once(setup,monkeypatch):
    executor=MockHandlerExecutor(agent_domain='general');executor.handler.return_value=AgentResult('ok')
    loop,ctx=loop_for(executor);loop.hooks=[ToolAuditHook()]
    entries=[]
    async def record(db,entry): entries.append(entry)
    monkeypatch.setattr('services.agent.tool_audit.record_tool_audit',record)
    loop._register_result_files=Mock(side_effect=ConnectionError('artifact delivery unavailable'))
    with pytest.raises(ConnectionError):
        await loop._execute_tools([tc('social_crawler',{'platform':'dy','keywords':'overview'},'a'),tc('web_search',{'query':'x'},'b')],[], '',ctx)
    await asyncio.sleep(0)
    assert executor.handler.await_count==2 and len(entries)==2
    assert [entry.status for entry in entries]==['success','success']


@pytest.mark.parametrize('case', ['file','image','form','string'])
def test_rollback_reader_handles_new_non_text_shell_with_documented_type_loss(setup,case):
    _,raw=sample(case,setup[1]);result,binding=envelope(raw);payload=encode_result(result)
    legacy=old_function('deserialize_tool_result')(payload)
    assert isinstance(legacy, (AgentResult,str))
    if case=='string': assert legacy==raw
    elif case=='file':
        assert legacy.summary==raw.to_tool_content() and legacy.file_ref is None
    else:
        assert legacy.summary==result.display['text']
        assert not hasattr(legacy,'form') and not hasattr(legacy,'image_url')
    assert restore(payload,binding).artifacts==result.artifacts


@pytest.mark.parametrize('exception', [RuntimeError('provider lost'), TimeoutError('late'), PermissionError('denied')])
@pytest.mark.parametrize('started', [False, True])
def test_exception_payload_contains_descriptors_only(exception,started):
    _,binding=envelope('unused');call,context,decision=binding
    original=ToolResult.from_exception(exception,call=call,context=context,decision=decision,handler_started=started)
    recovered=restore(encode_result(original),binding)
    assert recovered.status==original.status and recovered.execution==original.execution
    assert recovered.error==original.error and recovered.is_failure
    assert recovered.model_content('chat')==original.model_content('chat')
    assert recovered.exception is not exception  # recreate a safe builtin, never deserialize an exception object
    assert recovered.error.safe_to_retry is False


async def test_corrupt_cache_never_falls_back_to_business(setup):
    result,_=envelope('ok');payload=encode_result(result);payload['tool_result']['version']=999
    executor=MockHandlerExecutor(agent_domain='general');cache=Mock(get=Mock(return_value=payload))
    out=await executor.tool_runtime.execute('social_crawler',{'file':'overview'},cache=cache)
    assert out.is_failure and out.execution.status=='not_started'
    executor.handler.assert_not_awaited();cache.put.assert_not_called()


@pytest.mark.parametrize('write_version',[0,1])
def test_reader_first_writer_also_excludes_runtime_handles(monkeypatch,write_version):
    monkeypatch.setattr(get_settings(),'tool_result_payload_write_version',write_version)
    class DB:
        def __str__(self): raise AssertionError('runtime handle must not be stringified')
    raw=AgentResult('table',format=OutputFormat.TABLE,metadata={'db':DB()},columns=[])
    result,_=envelope(raw)
    payload=serialize_tool_result(result)
    assert 'db:' not in payload['summary']
    assert 'object at' not in json.dumps(payload)


def test_cache_bounds_include_artifacts_even_with_small_summary(setup):
    cache=ToolResultCache()
    result,_=envelope(AgentResult('ok',emit_payloads=[{'kind':'diagram','source':'x'*8100}]))
    cache.put('social_crawler',{'file':'overview'},result)
    assert cache.get('social_crawler',{'file':'overview'}) is None


def test_legacy_shell_of_cancelled_result_is_never_success():
    _,binding=envelope('unused');call,context,decision=binding
    result=ToolResult.from_exception(asyncio.CancelledError('cancelled'),call=call,context=context,decision=decision,handler_started=True)
    legacy=old_function('deserialize_tool_result')(encode_result(result))
    assert legacy.is_failure and legacy.status=='error'


@pytest.mark.parametrize('value', [object(), threading.Lock(), RuntimeError('private'),
    {'db': object()}, 'x' * (MAX_STRING + 1), {'data': ['x' * MAX_STRING] * 5}])
def test_legacy_raw_writer_cannot_bypass_payload_safety(value):
    with pytest.raises(ToolPayloadError): serialize_tool_result(value)


async def test_scheduled_crawler_recovery(setup, monkeypatch):
    name = "social_crawler"
    executor = MockHandlerExecutor(
        agent_domain="general", task_id="schedule", execution_mode="scheduled", tool_entrypoint="model",
        allowed_tool_names={name}, tool_policy_snapshot={"version": 1, "allowed_tools": [name]},
    )
    executor._handlers[name] = executor._social_crawler
    monkeypatch.setattr(get_settings(), "crawler_enabled", True)
    from services.crawler.errors import CrawlFailure
    from services.crawler.models import CrawlItem, CrawlPreview, CrawlResult
    service = Mock()
    service.execute = AsyncMock(side_effect=[
        CrawlResult("dy", error=CrawlFailure.PROCESS_ERROR),
        CrawlResult("dy", [CrawlItem("dy", "ok")], total_found=1),
        CrawlResult("dy", [CrawlItem("dy", "fresh")], total_found=1),
    ])
    service.format_preview.side_effect = lambda items: CrawlPreview(items[0].title, 1, False)
    monkeypatch.setattr("services.crawler.service.CrawlerService", lambda: service)
    loop, ctx = loop_for(executor)
    loop.hooks = [ToolAuditHook()]
    entries = []

    async def record(db, entry):
        entries.append(entry)

    monkeypatch.setattr("services.agent.tool_audit.record_tool_audit", record)
    results = []
    for identity in "abcd":
        if identity == "d":
            loop._cache = ToolResultCache()
        call = tc(name, {"platform": "dy", "keywords": "test"}, identity)
        await loop._execute_tools([call], ctx.selected_tools, "", ctx)
        results.append(loop._turn_tool_outcomes[0][1])
    await asyncio.sleep(0)
    assert [(e.status, e.is_cached) for e in entries] == [
        (r.status, r.execution.cached) for r in results
    ]
    failed, recovered, hit, fresh = results
    assert failed.error.retryable and failed.execution.status == "succeeded"
    assert [(r.status, r.execution.cached) for r in results] == [
        ("error", False), ("success", False), ("success", True), ("success", False),
    ]
    assert recovered.raw.summary == hit.raw.summary == "ok" and fresh.raw.summary == "fresh"
    assert service.execute.await_count == 3


@pytest.mark.parametrize("state", ["error", "uncertain", "cancelled"])
async def test_old_cache_snapshot_respects_execution_state(setup, state):
    executor = MockHandlerExecutor(agent_domain="general")
    executor.handler.return_value = AgentResult("temporary", status="error")
    args = {"platform": "dy", "keywords": "test"}
    runtime = executor.tool_runtime
    original = await runtime.execute("social_crawler", args, call_id="old")
    if state != "error":
        original = replace(original, execution=replace(
            original.execution, status="uncertain", cancelled=state == "cancelled",
        ))
    cache = Mock(get=Mock(return_value=encode_result(original)))
    executor.handler.return_value = "fresh"
    call = runtime.execute("social_crawler", args, call_id="new", cache=cache)
    if state == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        result = await call
        assert not result.execution.cached
        if state == "error":
            assert result.raw == "fresh"
        else:
            assert result.is_failure and not result.execution.handler_started
    assert executor.handler.await_count == (2 if state == "error" else 1)


@pytest.mark.parametrize("stage", ["uncertain", "not_dispatched"])
async def test_old_cache_timeout_respects_business_outcome(setup, stage):
    executor = MockHandlerExecutor(agent_domain="general")
    executor.handler.return_value = AgentResult(
        "prior", status="timeout", error_message="TOOL_TIMEOUT",
        metadata={"submission_state": stage, "public_error_code": "TOOL_TIMEOUT", "retryable": False},
    )
    args = {"platform": "dy", "keywords": "test"}
    runtime = executor.tool_runtime
    original = await runtime.execute("social_crawler", args, call_id="old")
    assert original.execution.status == "succeeded" and original.outcome == stage
    assert original.error.kind == "TOOL_TIMEOUT"
    cache = Mock(get=Mock(return_value=encode_result(original)))
    executor.handler.return_value = "fresh"
    result = await runtime.execute("social_crawler", args, call_id="new", cache=cache)
    assert not result.execution.cached
    if stage == "uncertain":
        assert executor.handler.await_count == 1
        assert result.error.kind == "TOOL_PREVIOUS_UNCERTAIN"
        assert not result.execution.handler_started and not result.error.safe_to_retry
    else:
        assert executor.handler.await_count == 2 and result.raw == "fresh"


def test_workspace_image_binding_stays_private_and_old_payload_readable():
    from schemas.multimodal import FileReadResult
    from services.tools.result_payload import EXTENSION
    raw = FileReadResult(type='image', text='原图片', image_url='https://invalid/image', _resource_ref='binding')
    result, binding = envelope(raw)
    payload = encode_result(result)
    assert restore(payload, binding).raw._resource_ref == 'binding'
    assert 'binding' not in str(result.model_content('chat'))
    # Pre-extension readers still construct the original three-field record.
    assert FileReadResult(**payload[EXTENSION]['raw']).image_url == raw.image_url
    payload[EXTENSION].pop('workspace_image_ref')
    assert restore(payload, binding).raw._resource_ref is None


async def test_cache_cannot_cross_method_ceiling_or_reuse_unscoped_entry(setup):
    cache = ToolResultCache()
    executor = MockHandlerExecutor(agent_domain='general')
    runtime = executor.tool_runtime
    ctx = runtime.context()
    args = {'platform': 'dy', 'keywords': 'sample'}
    old = {**args, '_tool_cache_scope': [ctx.actor_user_id, ctx.workspace_owner_id,
           ctx.org_id, ctx.conversation_id, ctx.task_id, ctx.context_scope, ctx.execution_mode, ctx.agent_domain]}
    cache.put('social_crawler', old, AgentResult('old'))
    executor.handler.return_value = AgentResult('fresh')
    for index, (ceiling, hit) in enumerate([(None, False), (None, True), ({'social_crawler'}, False),
                                             ({'social_crawler'}, True), (set(), False)]):
        executor.allowed_tool_names = ceiling
        result = await runtime.execute('social_crawler', args, call_id=str(index), cache=cache)
        assert result.execution.cached is hit
        if ceiling == set():
            assert result.execution.status == 'not_started'
        else:
            assert result.raw.summary == 'fresh'
    assert executor.handler.await_count == 2


async def test_search_empty_receipt_chain(setup, monkeypatch):
    """A completed HTTP search with no usable evidence is still empty after persistence."""
    from schemas.message import serialize_content_parts
    from services.agent.tool_executor import ToolExecutor
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.handlers.chat.tool_loop import apply_tool_results, build_running_step
    from services.handlers.tool_loop_context import ToolLoopContext
    from services.tools.business_facts import project_messages
    from tests.test_web_search_provider import _http_client, _response
    from tests.tool_runtime_support import IdentityDB

    settings = get_settings()
    monkeypatch.setattr(settings, 'web_search_provider', 'doubao')
    monkeypatch.setattr(settings, 'web_search_ark_api_key', 'offline')
    client = _http_client(_response({'status': 'completed', 'output': [
        {'type': 'web_search_call', 'action': {'queries': ['rare']}}]}))
    monkeypatch.setattr('services.agent.web_search.doubao_provider.httpx.AsyncClient', lambda **kw: client)
    runtime = ToolExecutor(IdentityDB(), 'u1', 'c1', 'o1', task_id='task1').tool_runtime
    call = ToolCall('lookup', 'web_search', {'query': 'rare'})
    result = await runtime.execute(call.name, dict(call.arguments), call_id=call.call_id)
    client.post.assert_awaited_once()
    assert client.post.await_args.kwargs['json']['input'] == 'rare'
    assert result.execution.status == 'succeeded' and result.status == 'empty'
    binding = (call, runtime.context(call.call_id), result.decision)

    def check(payload):
        recovered = restore(payload, binding)
        entry = {'id': call.call_id, 'name': call.name}
        blocks, messages = [build_running_step(entry)], []
        apply_tool_results(tool_results=[(entry, recovered, recovered.is_failure, recovered.raw.summary)],
                           messages=messages, content_blocks=blocks, start_times={}, tool_context=ToolLoopContext())
        saved, = serialize_content_parts(build_content_parts(json.loads(json.dumps(blocks)), fallback_text=''))
        message, = project_messages(messages)
        assert message['tool_call_id'] == saved['tool_call_id'] == call.call_id
        assert saved['business_facts']['business_status'] == 'empty', 'web_search saved business_status'
        content = message['content']
        marker = content[-1]['text'] if isinstance(content, list) else content.splitlines()[-1]
        assert json.loads(marker)['platform_metadata']['state']['business_status'] == 'empty'

    original = encode_result(result)
    check(original)
    # A coherent wrong producer record can pass schema and internal status consistency checks.
    changed = ToolResult.wrap(replace(result.raw, status='success'), call=call,
                              context=binding[1], decision=result.decision)
    with pytest.raises(AssertionError, match='web_search saved business_status'):
        check(encode_result(changed))
    check(original)
    client.post.assert_awaited_once()


async def test_actor_original_link_chain(setup, monkeypatch):
    from services.agent.tool_executor import ToolExecutor
    from services.handlers.chat.tool_lifecycle import ActorToolLifecycle
    from tests.tool_runtime_support import IdentityDB

    store = InvocationStore()
    host = actor_harness(store)
    kernel = SimpleNamespace(execute=AsyncMock(return_value=AgentResult('42')))
    monkeypatch.setattr('services.sandbox.functions.build_sandbox_executor', lambda **kw: kernel)
    monkeypatch.setattr('services.sandbox.kernel_manager.get_kernel_manager', Mock())
    monkeypatch.setattr(ToolExecutor, '_record_sandbox_metric', Mock())
    monkeypatch.setattr(ToolExecutor, '_record_sandbox_knowledge', Mock())
    args = {'code': 'print(6 * 7)', 'description': '计算'}
    key = dict(task_id='task1', conversation_id='c1', turn_id='turn', tool_call_id='calculate')
    store.lookup = Mock(wraps=store.lookup)
    store.begin = Mock(wraps=store.begin)

    async def invoke_code(recover):
        runtime = ToolExecutor(IdentityDB(), 'u1', 'c1', 'o1', task_id='task1').tool_runtime
        lifecycle = ActorToolLifecycle(host, runtime.context('calculate'), recovery_only=recover)
        result = await runtime.execute('code_execute', args, call_id='calculate', lifecycle=lifecycle)
        store.lookup.assert_called_with(**key)
        return result

    initial = await invoke_code(False)
    assert initial.status == 'success' and initial.raw.summary == '42' and initial.receipt_id
    completed, = store.completed
    start = store.begin.call_args.kwargs
    assert start['tool_name'] == 'code_execute' and start['args_hash'] == hash_tool_arguments(args)
    assert all(start[k] == v for k, v in key.items())
    assert all(completed[k] == key[k] for k in ('task_id', 'turn_id', 'tool_call_id'))
    row = dict(tool_name=start['tool_name'], args_hash=start['args_hash'],
               status=completed['status'], result=json.loads(json.dumps(completed['result'])))

    def check(result):
        assert result.execution.replayed, 'code_execute original calculate missing'
        assert result.audit['origin']['tool_call_id'] == 'calculate'
        assert result.execution.attempts == 0 and result.receipt_id == initial.receipt_id
        assert result.raw.summary == '42'

    store.row = row
    check(await invoke_code(True))
    store.row = None
    lost = await invoke_code(True)
    assert lost.execution.status == 'uncertain' and 'ACTOR_RECOVERY_UNRECORDED_EFFECT' in str(lost.exception)
    with pytest.raises(AssertionError, match='code_execute original calculate missing'):
        check(lost)
    store.row = row
    check(await invoke_code(True))
    assert store.lookup.call_count == 4 and len(store.completed) == 1
    store.begin.assert_called_once()
    kernel.execute.assert_awaited_once_with(args['code'], args['description'])
