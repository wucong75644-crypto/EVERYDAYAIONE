"""Exercise the checkpointed Actor argument guard through normal batch and recovery entry points."""

import copy
import asyncio
import hashlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.conversation_commands import SafePoint
from services.handlers.chat import tool_argument_repairs as repairs
from services.handlers.chat.execution_engine import _execute_tools, _run_loop
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution.pending_batch import pending_calls, recover_pending_batch
from services.task_execution.user_changes import UserChange, UserChanges
from tests.test_model_directed_loop import case, execute
from tests.test_task_execution_model_bridge import call
from tests.tool_context_test_utils import parse_json_tool_content


WEB = {'name': 'web_search', 'parameters': {
    'type': 'object', 'required': ['query'],
    'properties': {'query': {'type': 'string'}, 'page': {'type': 'integer'}},
}}


@pytest.fixture(autouse=True)
def disable_compaction(monkeypatch):
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())


def setup(callback=None):
    runtime, prepared, handler, request = case(callback)
    request = replace(request, context_anchor=SimpleNamespace(input_message_id='source-input-1'))
    prepared.content_visible_tools = {'web_search': WEB}

    async def dispatch(calls, *_args, **_kwargs):
        return [(entry, '查询结果', False, '查询结果') for entry in calls]

    handler._execute_tool_calls.side_effect = dispatch
    return runtime, prepared, handler, request


def error_code(messages, call_id):
    result = next(item for item in messages if item.get('tool_call_id') == call_id)
    return parse_json_tool_content(result['content'])['code']


@pytest.mark.asyncio
@pytest.mark.parametrize('direct', [True, False])
async def test_changed_arguments_and_successful_pages_do_not_reset_corrections(direct):
    runtime, prepared, handler, request = setup()
    if not direct:
        runtime.task_bootstrap = None
    first = call('web_search', {'keyword': '花'}, 'bad-1')
    page1 = call('web_search', {'query': '花', 'page': 1}, 'page-1')
    await execute(runtime, prepared, handler, request, [first, page1])
    assert error_code(prepared.messages, 'bad-1') == repairs.INVALID
    assert not repairs.stopped(runtime, request)
    assert handler._execute_tool_calls.await_args.args[0] == [page1]

    page2 = call('web_search', {'query': '花', 'page': 2}, 'page-2')
    second = call('web_search', {'query': ['花'], 'page': 2}, 'bad-2')
    duplicate = call('web_search', {'query': 1}, 'bad-2-copy')
    await execute(runtime, prepared, handler, request, [second, page2, duplicate])
    assert error_code(prepared.messages, 'bad-2') == repairs.INVALID
    assert error_code(prepared.messages, 'bad-2-copy') == repairs.INVALID
    assert handler._execute_tool_calls.await_args.args[0] == [page2]
    assert list(repairs.read(runtime).counts.values()) == [2]

    third = {'id': 'bad-3', 'name': 'web_search', 'arguments': '{"query":"花","query":"草"}'}
    await execute(runtime, prepared, handler, request, [third])
    assert error_code(prepared.messages, 'bad-3') == repairs.EXHAUSTED
    assert repairs.stopped(runtime, request)
    assert handler._tool_result_stop_reason == repairs.STOP
    assert handler._execute_tool_calls.await_count == 2

    # Only an authenticated new input or a delivered steer changes the version.
    amended = replace(request, context_anchor=SimpleNamespace(input_message_id='source-input-2'))
    assert not repairs.stopped(runtime, amended)
    correction = '使用我刚上传的新素材'
    runtime.task_user_changes = UserChanges(root_task_id=runtime.task_id, items=(UserChange(
        event_id=uuid4(), owner_task_id=runtime.task_id, message=correction, delivered=True,
        message_sha256=hashlib.sha256(correction.encode()).hexdigest(),
    ),))
    assert not repairs.stopped(runtime, request)
    await execute(runtime, prepared, handler, request, [call('web_search', {'typo': True}, 'bad-new')])
    assert error_code(prepared.messages, 'bad-new') == repairs.INVALID
    assert list(repairs.read(runtime).counts.values()) == [1]


@pytest.mark.asyncio
async def test_restart_keeps_the_pre_dispatch_rejection_and_does_not_charge_it_twice():
    snapshots = []

    async def save(point, payload):
        snapshots.append((point, copy.deepcopy(payload)))
        return {'outcome': 'saved'}

    runtime, prepared, handler, request = setup(save)
    await execute(runtime, prepared, handler, request, [call('web_search', {'typo': 1}, 'first')])

    class ConnectionLost(Exception):
        pass

    handler._execute_tool_calls.side_effect = ConnectionLost
    valid = call('web_search', {'query': '实际问题'}, 'valid')
    bad = call('web_search', {'query': True}, 'second')
    broken = dict(name='web_search', id='broken', arguments='{')
    with pytest.raises(ConnectionLost):
        await execute(runtime, prepared, handler, request, [broken, bad, valid])

    boundary, checkpoint = snapshots[-1]
    assert boundary == SafePoint.BEFORE_TOOL
    assert error_code(checkpoint['messages'], 'broken') == repairs.INVALID
    assert error_code(checkpoint['messages'], 'second') == repairs.INVALID
    assert handler._execute_tool_calls.await_args.args[0] == [valid]
    assert [c['id'] for c in pending_calls(checkpoint['messages'])[0]] == ['valid']

    restored, restored_prepared, restored_handler, _ = setup(save)
    restored.task_id, restored.turn_id = runtime.task_id, runtime.turn_id
    restored.conversation_id = runtime.conversation_id
    restored.checkpoint_base = copy.deepcopy(checkpoint)
    restored_prepared.messages = copy.deepcopy(checkpoint['messages'])
    restored_prepared.content_visible_tools = {}
    await recover_pending_batch(
        prepared=restored_prepared, runtime=restored, request=request, handler=restored_handler,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=copy.deepcopy(checkpoint['content_blocks']),
        cancellation_event=restored.cancellation_event, model_round=2, execute_tools=_execute_tools,
        repeated_tool_call_guard=None,
    )
    assert restored_handler._execute_tool_calls.await_args.args[0] == [valid]
    assert restored_handler._execute_tool_calls.await_args.kwargs['recovery_only'] is True
    assert not pending_calls(restored_prepared.messages)[0]
    assert error_code(restored_prepared.messages, 'second') == repairs.INVALID
    assert list(repairs.read(restored).counts.values()) == [2]

    restored_prepared.content_visible_tools = {'web_search': WEB}
    await execute(restored, restored_prepared, restored_handler, request, [
        call('web_search', {'wrong_selector': '草'}, 'third'),
    ])
    assert error_code(restored_prepared.messages, 'third') == repairs.EXHAUSTED
    assert restored_handler._execute_tool_calls.await_count == 1
    assert repairs.stopped(restored, request)


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', [('search_word', 'keyword', 'condition'), ('condition',) * 3])
async def test_main_model_loop_ends_after_three_invalid_attempts(monkeypatch, fields):
    runtime, prepared, handler, request = setup()
    runtime.task_bootstrap = None
    unknown_fields = iter(fields)
    sampled = []

    async def sample(*_args, **kwargs):
        sampled.append(kwargs['model_round'])
        field = next(unknown_fields)
        return '', '', [call('web_search', {field: '库存'}, str(len(sampled)))], set()

    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_tool_turn', lambda **_: [
        {'type': 'function', 'function': WEB},
    ])
    blocks = []
    await _run_loop(
        handler=handler, request=request, prepared=prepared, runtime=runtime,
        cancellation_event=asyncio.Event(), sink=CollectingExecutionSink(), totals=StreamTotals(),
        blocks=blocks,
    )
    assert sampled == [0, 1, 2]
    assert blocks[-1]['text'] == repairs.STOP
    detail = parse_json_tool_content(next(m['content'] for m in prepared.messages if m.get('tool_call_id') == '3'))
    assert detail['code'] == repairs.EXHAUSTED
    assert detail['recovery'] == {'action': 'stop'}
    assert detail['issues'] and detail['allowed_fields'] == ['query', 'page']
    assert detail['submission_state'] == 'not_dispatched'
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_distinct_declared_operation_still_gets_its_own_attempt():
    runtime, prepared, handler, request = setup()
    runtime.task_bootstrap = None
    name = 'manage_scheduled_task'
    prepared.content_visible_tools = {name: {'parameters': {
        'type': 'object',
        'required': ['action'],
        'additionalProperties': False,
        'properties': {'action': {'type': 'string', 'enum': ['create', 'list']}},
    }}}
    for number in range(2):
        await execute(runtime, prepared, handler, request, [
            call(name, {'action': 'create', f'wrong_{number}': True}, f'create-{number}'),
        ])
    await execute(runtime, prepared, handler, request, [
        call(name, {'action': 'create', 'unknown': True}, 'create-exhausted'),
        call(name, {'action': 'list', 'unknown': True}, 'list-first'),
    ])
    assert error_code(prepared.messages, 'create-exhausted') == repairs.EXHAUSTED
    assert error_code(prepared.messages, 'list-first') == repairs.INVALID
    assert not repairs.stopped(runtime, request)
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_server_continuation_keeps_the_original_user_input_budget():
    runtime, prepared, handler, request = setup()
    runtime.task_bootstrap = None
    await execute(runtime, prepared, handler, request, [call('web_search', {'bad': 1}, 'first')])
    continued, prepared, handler, continuation_request = setup()
    continued.task_bootstrap = None
    continued.checkpoint_base = {
        **copy.deepcopy(runtime.checkpoint_base),
        '_continuation_input': {'kind': 'continuation'},
    }
    continuation_request = replace(continuation_request, context_anchor=None)
    await execute(continued, prepared, handler, continuation_request, [
        call('web_search', {'bad': 2}, 'after-event'),
    ])
    assert error_code(prepared.messages, 'after-event') == repairs.INVALID
    assert list(repairs.read(continued).counts.values()) == [2]
    assert repairs.read(continued).input_id == 'source-input-1'


@pytest.mark.parametrize('source_code', ['CONTENT_BASE_VERSION_CHANGED', 'IMAGE_CANVAS_REFERENCE_REQUIRED', 'IMAGE_DIMENSIONS_UNAVAILABLE'])
def test_saved_source_and_schema_errors_share_one_persisted_correction_budget(source_code):
    import json

    runtime, prepared, _, request = setup()
    offer = {'generate_video': {'name': 'generate_video', 'parameters': {
        'type': 'object', 'required': ['content_source'],
        'properties': {'content_source': {'type': 'object'}},
    }}}
    schema_error = call('generate_video', {'unexpected': True}, 'invalid-schema')
    stale = call('generate_video', {'content_source': {'item_index': 2}}, 'invalid-source')
    errors = {'invalid-source': (source_code, '来源或尺寸需要核对')}
    first = repairs.Batch.prepare(runtime, request, [schema_error, stale], offer)
    # Working notes can checkpoint the schema failures before source projection.
    first.record(runtime, prepared.messages, [])
    combined = repairs.Batch.with_sources(runtime, request, [schema_error, stale], errors, first)
    assert list(combined.state.counts.values()) == [1]
    assert json.loads(combined.rejections['invalid-source'])['submission_state'] == 'not_dispatched'
    combined.record(runtime, prepared.messages, [])

    second = repairs.Batch.with_sources(runtime, request, [stale], errors)
    second.record(runtime, prepared.messages, [])
    third = repairs.Batch.prepare(runtime, request, [schema_error], offer)
    assert list(third.state.counts.values()) == [3]
    assert third.state.stopped


@pytest.mark.asyncio
async def test_missing_planner_count_is_rejected_before_dispatch_and_uses_existing_repair_ledger():
    from services.handlers.chat.content_tools import model_tools
    from services.tools import build_legacy_catalog
    runtime,prepared,handler,request=setup()
    spec,=model_tools([build_legacy_catalog().require('plan_ecommerce_images').to_schema()])
    prepared.content_visible_tools={'plan_ecommerce_images':spec['function']}
    missing=call('plan_ecommerce_images',{'references':[{'file_id':'source','role':'product'}]},'missing-count')
    await execute(runtime,prepared,handler,request,[missing])
    handler._execute_tool_calls.assert_not_awaited()
    assert error_code(prepared.messages,'missing-count')==repairs.INVALID
    assert list(repairs.read(runtime).counts.values())==[1]
    # The next attempt supplies the user's actual count, without rewriting input or selecting a new Skill.
    corrected=call('plan_ecommerce_images',{'references':[{'file_id':'source','role':'product'}],'image_count':3},'correct-count')
    await execute(runtime,prepared,handler,request,[corrected])
    handler._execute_tool_calls.assert_awaited_once()
    assert handler._execute_tool_calls.await_args.args[0]==[corrected]


@pytest.mark.asyncio
async def test_direct_image_native_schema_rejects_unknown_fields_before_dispatch():
    from services.tools.catalog import build_capability_catalog

    runtime, prepared, handler, request = setup()
    schema = build_capability_catalog().require('generate_image').to_schema()
    prepared.content_visible_tools = {'generate_image': schema['function']}
    blocks = await execute(runtime, prepared, handler, request, [call('generate_image', {
        'mode': 'image_to_image', 'prompt': '原文',
        'negative_prompt': '请保留手柄', 'reference_images': '[]',
    }, 'bad-image')])
    result = next(message for message in prepared.messages if message.get('tool_call_id') == 'bad-image')
    detail = parse_json_tool_content(result['content'])
    assert detail['code'] == repairs.INVALID
    assert {issue['path'] for issue in detail['issues']} == {'$.negative_prompt', '$.reference_images'}
    from services.handlers.chat.outcome_builder import build_content_parts
    assert build_content_parts(blocks, fallback_text='') == []
    assert repairs.unresolved_image_batch(runtime, request, prepared.messages, blocks)
    updated = replace(request, context_anchor=SimpleNamespace(input_message_id='source-input-2'))
    assert not repairs.unresolved_image_batch(runtime, updated, prepared.messages, blocks)
    assert not repairs.stopped(runtime, request)
    assert runtime.task_execution_state is None
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_parameter_rejection_can_continue_after_model_returns_early(monkeypatch):
    from services.tools.catalog import build_capability_catalog
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.task_execution import content_objects
    from services.agent.agent_result import AgentResult
    from services.task_execution.image_binding import bind_image_call
    from services.task_execution.reducer import reserve_operation, record_operation
    from services.tools import ToolCall
    from uuid import UUID
    import json

    runtime, prepared, handler, request = setup()
    catalog = build_capability_catalog()
    schema = catalog.require('generate_image').to_schema()
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_tool_turn', lambda **_: [schema])
    prepared.content_controls_available = True
    await execute(runtime, prepared, handler, request, [call(content_objects.SAVE, {'document': {
        'title': '已有原稿', 'items': [{'title': '图一', 'body': '完整原文', 'materials': [],
            'options': {'aspect_ratio': '3:4'}}],
    }}, 'saved')])
    row = content_objects.catalog(runtime.task_execution_state)[0]
    reference = {key: row[key] for key in ('artifact_id', 'sha256')} | {'item_index': 1}
    bad = call('generate_image', {'content_source': reference, 'negative_prompt': '额外字段'}, 'bad')
    corrected = call('generate_image', {'content_source': reference}, 'corrected')
    runtime.task_image_resource_resolver = SimpleNamespace(
        prepare_request=AsyncMock(return_value=({'mode': 'text_to_image', 'prompt': '完整原文'}, [], None)))
    runtime.task_operation_store = SimpleNamespace(registry=catalog)

    async def accept(calls, *_args, **_kwargs):
        raw, = calls
        args = json.loads(raw['arguments'])
        assert '完整原文' in args['prompt']
        state = runtime.task_execution_state
        call_binding = bind_image_call(state, ToolCall(raw['id'], raw['name'], args), catalog)
        state, operation, _ = reserve_operation(state, expected_revision=state.revision, step_id=call_binding.step_id,
            capability='platform.generate_image', effect_key=call_binding.effect_key, effect_version=1,
            arguments=args, owner_task_id=UUID(runtime.task_id), invocation_id=raw['id'])
        state = state.model_copy(update={'operations': (operation.model_copy(update={'tool_name': 'generate_image'}),)})
        child = str(uuid4())
        runtime.task_execution_state = record_operation(state, operation.id, owner_task_id=UUID(runtime.task_id),
            status='accepted', receipt_ref='task:' + child)
        return [(raw, AgentResult('测试回执', metadata={'accepted': True, 'task_id': child}), False, '测试回执')]

    handler._execute_tool_calls.side_effect = accept

    async def sample(current, *_args, model_round, **_kwargs):
        if model_round == 0:
            return '', '', [bad], set()
        if model_round == 1:
            assert error_code(current.messages, 'bad') == repairs.INVALID
            return '', '', [], set()
        if model_round == 2:
            assert any(message.get('content') == repairs.IMAGE_REPAIR_NUDGE for message in current.messages)
            return '', '', [corrected], set()
        return '本地工具已完成。', '', [], set()

    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    blocks = []
    await _run_loop(handler=handler, request=request, prepared=prepared, runtime=runtime,
        cancellation_event=runtime.cancellation_event, sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=blocks)
    assert handler._execute_tool_calls.await_count == 1, [block.get('output') for block in blocks]
    assert [item['id'] for item in handler._execute_tool_calls.await_args.args[0]] == ['corrected']
    assert not repairs.unresolved_image_batch(runtime, request, prepared.messages, blocks)
    assert runtime.task_execution_state.status == 'waiting_dependencies'
    assert all(getattr(part, 'tool_call_id', None) != 'bad' for part in build_content_parts(blocks, fallback_text=''))


@pytest.mark.parametrize('direct', [True, False])
async def test_social_uses_current_offer_before_dispatch(direct):
    from services.tools.catalog import build_capability_catalog
    from services.tools.model_contracts import project_model_tool

    runtime, prepared, handler, request = setup()
    if not direct:
        runtime.task_bootstrap = None
    name = 'social_crawler'
    offer = project_model_tool(build_capability_catalog().require(name).to_schema())['function']
    offer['parameters']['properties']['max_results']['maximum'] = 4
    prepared.content_visible_tools = {name: offer}
    args = {'platform': 'ks', 'keywords': '春季,文具'}
    await execute(runtime, prepared, handler, request, [call(name, dict(args, max_results=5), 'bad')])
    assert error_code(prepared.messages, 'bad') == repairs.INVALID
    handler._execute_tool_calls.assert_not_awaited()
    fixed = call(name, dict(args, max_results=4), 'fixed')
    await execute(runtime, prepared, handler, request, [fixed])
    assert handler._execute_tool_calls.await_count == 1
    assert handler._execute_tool_calls.await_args.args[0] == [fixed]


@pytest.mark.parametrize('direct', [True, False])
async def test_reach_duplicate_is_rejected_before_actor_dispatch(direct):
    from services.tools.catalog import build_capability_catalog
    from services.tools.model_contracts import project_model_tool

    runtime, prepared, handler, request = setup()
    if not direct:
        runtime.task_bootstrap = None
    name = 'agent_reach'
    prepared.content_visible_tools = {name: project_model_tool(build_capability_catalog().require(name).to_schema())['function']}
    raw = '{"query":"original","task":"查询纸张","platform":"auto","action":"search","query":"paper"}'
    await execute(runtime, prepared, handler, request, [{'name': name, 'arguments': raw, 'id': 'duplicate'}])
    assert error_code(prepared.messages, 'duplicate') == repairs.INVALID
    handler._execute_tool_calls.assert_not_awaited()


def test_loop_equivalence():
    from services.agent.tool_loop_executor import ToolLoopExecutor
    from services.handlers.chat.execution_engine import _RepeatedToolCallGuard

    recent = []
    guard = _RepeatedToolCallGuard()
    for i, raw in enumerate(['{"a":1,"b":2}', '{ "b":2,"a":1}', '{"a":1, "b":2}']):
        batch = [dict(name='read', id=str(i), arguments=raw)]
        assert guard.observe(batch) == ('continue', 'nudge', 'stop')[i]
        assert ToolLoopExecutor._is_loop_detected(None, batch, recent) == (i == 2)
    for raw in ['{"a":0,"a":1,"b":2}', '{"a":1,"b":2}', '{"a":"a b"}', '{"a":"ab"}',
                '{"a":[1,2]}', '{"a":[2,1]}']:
        assert guard.observe([dict(name='read', arguments=raw)]) == 'continue'
    pair = [call('read', {'i': i}, str(i)) for i in range(2)]
    assert guard.observe(pair) == guard.observe(pair[::-1]) == 'continue'


@pytest.mark.parametrize('duplicate', [True, False])
async def test_corrected_third_sample_dispatches_once(monkeypatch, duplicate):
    runtime, prepared, handler, request = setup()
    runtime.task_bootstrap = None
    invalid = '{"query":"wrong","query":"right"}' if duplicate else '{"query":false}'
    batches = [[invalid], [invalid] if duplicate else ['{', invalid], ['{"query":"right"}']]

    async def sample(*_args, model_round, **kwargs):
        if model_round == 3:
            return '完成', '', [], set()
        return '', '', [dict(name='web_search', arguments=raw, id=f'{model_round}-{i}')
                        for i, raw in enumerate(batches[model_round])], set()

    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_tool_turn',
                        lambda **_: [{'type': 'function', 'function': WEB}])
    await _run_loop(handler=handler, request=request, prepared=prepared, runtime=runtime,
                    cancellation_event=asyncio.Event(), sink=CollectingExecutionSink(),
                    totals=StreamTotals(), blocks=[])
    assert list(repairs.read(runtime).counts.values()) == [2]
    handler._execute_tool_calls.assert_awaited_once()
    assert [c['id'] for c in handler._execute_tool_calls.await_args.args[0]] == ['2-0']
    if not duplicate:
        assert error_code(prepared.messages, '1-1') == repairs.INVALID
        syntax = next(m for m in prepared.messages if m.get('tool_call_id') == '1-0')
        assert parse_json_tool_content(syntax['content'])['issues'][0]['character_offset'] == 1


async def test_changed_history_version_starts_a_new_read_streak(monkeypatch):
    from services.handlers.chat import content_tools
    from services.handlers.chat.execution_engine import _RepeatedToolCallGuard

    runtime, prepared, handler, request = case()
    prepared.content_controls_available = True
    message_id = str(uuid4())
    prepared.content_visible_tools = {content_tools.READ: {'parameters': {
        'type': 'object', 'properties': {'message_id': {'type': 'string'}}}}}
    guard = _RepeatedToolCallGuard()
    versions = iter([1, 2, 2])

    def read(*args):
        return {'messages': [{'message_id': message_id, 'content_index': 0,
                              'sha256': 'a' * 64, 'context_revision': next(versions)}]}

    monkeypatch.setattr(content_tools, 'source_text', read)
    for i, decision in enumerate(['continue', 'nudge', 'nudge', 'stop']):
        calls = [call(content_tools.READ, {'message_id': message_id}, str(i))]
        assert guard.observe(calls) == decision
        if decision != 'stop':
            await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request,
                                 calls=calls, blocks=[], turn=i, turn_text='', next_model_round=i+1,
                                 previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
                                 sink=CollectingExecutionSink(), repeated_tool_call_guard=guard)
            guard = guard.from_replay_context({'repeated_tool_call_guard': guard.replay_state()})


async def test_non_object_is_rejected_before_running_step():
    runtime, prepared, handler, request = setup()
    prepared.content_visible_tools = {'code_execute': {'parameters': {
        'type': 'object', 'properties': {'code': {'type': 'string'}}}}}
    blocks = await execute(runtime, prepared, handler, request, [
        dict(name='code_execute', id='non-object', arguments='[]')])
    handler._execute_tool_calls.assert_not_awaited()
    step = next(b for b in blocks if b.get('tool_call_id') == 'non-object')
    assert step['status'] == 'error' and '可用字段：code' in step['output']
    assert error_code(prepared.messages, 'non-object') == repairs.INVALID


@pytest.mark.parametrize('offered', [True, False])
async def test_plan_syntax_rejection_and_read_keep_one_recoverable_batch(monkeypatch, offered):
    snapshots = []

    async def save(point, payload):
        snapshots.append((point, copy.deepcopy(payload)))
        return {'outcome': 'saved'}

    runtime, prepared, handler, request = setup(save)
    calls = [call('update_task_plan', {'steps': [{'step': '资料', 'status': 'in_progress'}]}, 'notes'),
             dict(name='web_search', arguments='{', id='broken'),
             call('file_search', {'keyword': 'report'}, 'read')]
    if offered:
        calls.insert(2, call('web_search', {'query': False}, 'wrong-type'))
    tools = [{'type': 'function', 'function': WEB}] if offered else []
    prepared.content_visible_tools = {'web_search': WEB} if offered else {}

    async def sample(*_args, model_round, **kwargs):
        return ('', '', calls, set()) if not model_round else ('完成', '', [], set())

    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_tool_turn', lambda **_: tools)
    await _run_loop(handler=handler, request=request, prepared=prepared, runtime=runtime,
                    cancellation_event=runtime.cancellation_event, sink=CollectingExecutionSink(),
                    totals=StreamTotals(), blocks=[])
    handler._execute_tool_calls.assert_awaited_once()
    assert [c['id'] for c in handler._execute_tool_calls.await_args.args[0]] == ['read']
    for point, snapshot in snapshots:
        pending_calls(snapshot.get('messages', []))
    checkpoint = next(payload for point, payload in reversed(snapshots) if point == SafePoint.AFTER_TOOL)
    messages = checkpoint['messages']
    assert len([m for m in messages if m.get('tool_calls')]) == 1
    assert sorted(m['tool_call_id'] for m in messages if m['role'] == 'tool') == sorted(c['id'] for c in calls)
    assert not pending_calls(messages)[0]
    if offered:
        assert list(repairs.read(runtime).counts.values()) == [1]
    prepared.messages = messages
    await recover_pending_batch(prepared=prepared, runtime=runtime, request=request, handler=handler,
                                sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=[],
                                cancellation_event=runtime.cancellation_event, model_round=1,
                                execute_tools=_execute_tools, repeated_tool_call_guard=None)
    handler._execute_tool_calls.assert_awaited_once()


@pytest.mark.parametrize('raw', ['{', '{"query":false}'])
@pytest.mark.parametrize('third', ['invalid', 'corrected', 'independent'])
async def test_working_note_does_not_extend_argument_repair(monkeypatch, raw, third):
    snapshots = []

    async def save(point, payload):
        snapshots.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}

    runtime, prepared, handler, request = setup(save)
    rounds = []

    async def sample(*_args, model_round, **kwargs):
        rounds.append(model_round)
        if model_round >= (6 if third == 'invalid' else 3):
            return '完成', '', [], set()
        calls = [call('update_task_plan', {'steps': [{'step': '核实', 'status': 'in_progress'}]},
                      f'note-{model_round}'),
                 dict(name='web_search', arguments=raw, id=f'query-{model_round}')]
        if model_round == 2 and third == 'corrected':
            calls[1] = call('web_search', {'query': 'done'}, 'valid')
        if model_round == 2 and third == 'independent':
            calls.append(call('file_search', {'keyword': 'report'}, 'valid'))
        return '', '', calls, set()

    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    monkeypatch.setattr('services.handlers.chat.execution_engine.prepare_tool_turn',
                        lambda **_: [{'type': 'function', 'function': WEB}])
    await _run_loop(handler=handler, request=request, prepared=prepared, runtime=runtime,
                    cancellation_event=runtime.cancellation_event, sink=CollectingExecutionSink(),
                    totals=StreamTotals(), blocks=[])
    assert not pending_calls(prepared.messages)[0]
    if third != 'corrected':
        assert error_code(prepared.messages, 'query-2') == repairs.EXHAUSTED
    if third == 'invalid':
        assert rounds == [0, 1, 2]
        handler._execute_tool_calls.assert_not_awaited()
        terminal = next(s for s in snapshots if s.get(repairs.KEY, {}).get('stopped'))
        assert not pending_calls(terminal['messages'])[0]
        runtime.checkpoint_base = terminal
        assert repairs.stopped(runtime, request)
        assert list(repairs.read(runtime).counts.values()) == [3]
    else:
        assert rounds == [0, 1, 2, 3]
        handler._execute_tool_calls.assert_awaited_once()
        assert [c['id'] for c in handler._execute_tool_calls.await_args.args[0]] == ['valid']
        assert not repairs.stopped(runtime, request)


@pytest.mark.parametrize('code,action', [
    ('CONTENT_BLOCK_DISPLAY_ONLY', 'repair_arguments'),
    ('CONTENT_IMAGE_PROMPT_SELECTION_INCOMPLETE', 'repair_arguments'),
    ('CONTENT_IMAGE_MATERIAL_SELECTION_CHANGED', 'reload_source'),
])
def test_saved_image_preflight_recovery_is_limited_to_the_rejected_call(code, action):
    import json
    runtime, prepared, _, request = setup()
    calls = [call('generate_image', {}, key) for key in ('rejected', 'accepted', 'unknown')]
    calls.append(call('generate_video', {}, 'other-tool'))
    errors = {'rejected': (code, ''), 'unknown': ('CHAT_IMAGE_STATUS_UNKNOWN', ''),
              'other-tool': (code, '')}
    batch = repairs.Batch.with_sources(runtime, request, calls, errors)
    assert set(batch.rejections) == {'rejected'}
    batch.record(runtime, prepared.messages, [])
    detail = json.loads(prepared.messages[-1]['content'])
    assert detail['recovery']['action'] == action
    assert detail['code'] == code and detail['submission_state'] == 'not_dispatched'
    assert prepared.messages[-1]['tool_call_id'] == 'rejected'
    assert not repairs.stopped(runtime, request)


@pytest.mark.parametrize('purpose,code', [
    ('display', 'CONTENT_BLOCK_DISPLAY_ONLY'),
    ('input', 'CONTENT_IMAGE_PROMPT_SELECTION_INCOMPLETE'),
])
async def test_saved_image_input_rejection_is_recorded_before_dispatch(purpose, code):
    from services.task_execution import content_objects as co
    from tests.test_content_objects import ref
    runtime, prepared, handler, request = case()
    prepared.content_controls_available = True
    document = {'items': [{'blocks': [
        {'text': '主图', 'purpose': purpose}, {'text': '白色背景', 'purpose': 'input'}]}]}
    await execute(runtime, prepared, handler, request, [call(co.SAVE, {'document': document}, 'save')])
    row, = co.catalog(runtime.task_execution_state)
    _, _, item = co.load(runtime.task_execution_state, ref(row))
    source = dict(ref(row), block_ids=[item.blocks[0].id])
    await execute(runtime, prepared, handler, request, [
        call('generate_image', {'content_source': source}, 'bad-image')])
    detail = parse_json_tool_content(prepared.messages[-1]['content'])
    assert detail['code'] == code, detail
    assert detail['submission_state'] == 'not_dispatched'
    assert detail['recovery']['action'] == 'repair_arguments'
    handler._execute_tool_calls.assert_not_awaited()
