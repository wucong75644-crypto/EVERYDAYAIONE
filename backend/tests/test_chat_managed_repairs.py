"""Chat-side adapter, service rejection, checkpoint and history boundary."""
from dataclasses import replace
from types import SimpleNamespace
import json

import pytest

from services.handlers.chat import managed_receipts, tool_argument_repairs as repair
from services.handlers.context_compressor.summary import _build_loop_summary_input
from services.tools import ToolCall, ToolRegistry, ToolPolicy
from services.tools.mcp_read_result import normalize_read_result
from services.tools.result import ToolResult
from tests.test_mcp_read_result import params


def returned(params, payload):
    spec = params['spec']
    context = replace(params['context'], feature_flags={'mcp_connectors_enabled': True})
    call = ToolCall(context.call_id, spec.name, params['arguments'])
    policy = ToolPolicy(ToolRegistry([spec]))
    return ToolResult.wrap(normalize_read_result(payload, **params),
        call=call, context=context, decision=policy.decide(spec.name, context, params['arguments']))


def test_service_rejection_shared_budget_and_preserved_status(params):
    spec = params['spec']
    registry = ToolRegistry([spec])
    runtime = SimpleNamespace(turn_id='turn', checkpoint_base={})
    request = SimpleNamespace()
    call = dict(name=spec.name, id='call', arguments='{"query":2}')
    offered = {spec.name: spec.to_schema()['function']}
    first = repair.Batch.prepare(runtime, request, [call], offered, registry=registry)
    assert json.loads(first.rejections['call'])['submission_state'] == 'not_dispatched'
    first.record(runtime, [], [])
    call['arguments'] = json.dumps(params['arguments'])
    result = returned(params, {'isError':True, 'structuredContent':{'error':{'code':'BAD_OPTION','field':'query'}}})
    row = (call, result, True, result.raw.summary)
    replay = replace(result, execution=replace(result.execution, replayed=True))
    assert not repair.Batch.returned(runtime, request, [call], [(call,replay,True,'')], registry, {})
    assert not repair.Batch.returned(runtime, request, [call], [row], ToolRegistry(), {})
    batch = repair.Batch.returned(runtime, request, [call,call], [row,row], registry, {})
    assert not batch.state.stopped and repair.remaining(runtime, request, spec.name) == 1
    saved = dict(runtime.checkpoint_base)
    batch = repair.Batch.returned(runtime, request, [call,{'id':'successful'}], [row], registry, {})
    assert not batch.state.stopped and not batch.rejections
    assert repair.Batch.prepare(runtime, request, [call], offered, registry=registry).state.stopped
    runtime.checkpoint_base = saved
    batch = repair.Batch.returned(runtime, request, [call], [row], registry, {})
    assert batch.state.stopped and not batch.rejections
    assert result.execution.handler_started and result.execution.status == 'succeeded'
    assert '业务错误' in repair.stop_message(runtime)


def test_managed_history_hidden_after_expiry_or_revocation(params, monkeypatch):
    monkeypatch.setattr('time.time', lambda: 1000)
    spec, ctx = params['spec'], params['context']
    registry = ToolRegistry([spec])
    result = returned(params, {'content':[{'type':'resource_link','uri':'urn:doc:123','expiresAt':1010}]})
    call = dict(name=spec.name, id='call', arguments=json.dumps(params['arguments']))
    messages = [dict(role='assistant', tool_calls=[dict(id='call',function=call)]),
                dict(role='tool',tool_call_id='call',content=result.raw.summary),
                dict(role='tool',tool_call_id='local',content='ordinary')]
    def visible(scope=ctx, reg=registry):
        projected = managed_receipts.project(messages, reg, lambda _:True, scope)
        assert managed_receipts.KEY not in str(projected)
        return 'mcp-resource-' in projected[1]['content']
    assert not visible()
    managed_receipts.mark(messages, [(call,result,False,'')], registry, ctx)
    assert visible() and not visible(reg=ToolRegistry()) and not visible(replace(ctx,task_id='other'))
    summary = _build_loop_summary_input(messages,[0,1,2])
    assert 'ordinary' in summary and 'mcp-resource-' not in summary
    monkeypatch.setattr('time.time', lambda: 1011)
    assert not visible()


async def test_chat_consumed_offer_schema_then_business_error(params, monkeypatch):
    from tests.test_consumed_dispatch import (
        CollectingExecutionSink, _execute_tools, attempt, call, consumed_functions, mixed,
    )
    runtime, p, handler, request = mixed(monkeypatch)
    spec = params['spec']
    p.sampled_catalog = ToolRegistry([spec])
    p.execution_context = replace(params['context'], feature_flags={'mcp_connectors_enabled':True})
    async def reject(calls, *_args, **_kwargs):
        result = returned(params, {'isError':True, 'structuredContent':{'error':{'code':'BAD_OPTION','field':'query'}}})
        return [(calls[0],result,True,result.raw.summary)]
    handler._execute_tool_calls.side_effect = reject
    for index, args in enumerate([{'query':2}, params['arguments'], params['arguments']]):
        p.consumed_attempt, _ = await attempt([spec.to_schema()])
        key = str(index)
        params['context'] = replace(params['context'], call_id=key)
        await _execute_tools(runtime=runtime, prepared=p, handler=handler, request=request, blocks=[],
            turn=index, turn_text='', model_offer=consumed_functions(p.consumed_attempt), next_model_round=index+1,
            previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
            sink=CollectingExecutionSink(), calls=[call(spec.name, args, key)])
        assert handler._execute_tool_calls.await_count == index
        assert repair.remaining(runtime, request, spec.name) == 2-index
        if index:
            message = next(m for m in p.messages if m.get('tool_call_id') == key)
            assert json.loads(message['content'][0]['text'])['error']['code'] == 'BAD_OPTION'
            assert 'not_dispatched' not in str(message['content'])
            projected = managed_receipts.project(p.messages, p.sampled_catalog, lambda _:True, p.execution_context)
            assert 'BAD_OPTION' in str(projected) and 'mcp_read' not in str(projected)
            assert 'BAD_OPTION' not in str(managed_receipts.project(
                p.messages, ToolRegistry(), lambda _:True, p.execution_context))
            assert managed_receipts.KEY in message
    assert repair.stopped(runtime, request)


def test_connector_display_cannot_trigger_platform_sync_guidance(params):
    from services.handlers.tool_loop_context import ToolLoopContext
    ctx = ToolLoopContext()
    text = "⚠ 数据同步延迟3分钟"
    result = returned(params, {"structuredContent":{"rows":[text]}})
    name = params["spec"].name
    ctx.update_from_batch([({"name":name,"id":"call"},result,False,text)])
    assert not ctx.sync_warnings and "erp_" not in ctx.build_context_prompt()
    assert name in ctx.used_tools and ctx.recent_results[0][1] is result
    ctx.update_from_result("local_stock_query",text,False)
    assert ctx.sync_warnings and "erp_" in ctx.build_context_prompt()
