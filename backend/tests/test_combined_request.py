"""Cross-boundary cases from the combined review."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat import content_tools
from services.handlers.chat.execution_sink import WebSocketExecutionSink
from services.task_execution import request_resolution as rr, request_window as window
from services.task_execution.content_completion import phase
from tests.test_request_action_limit import route, WAIT, check_analysis
from tests.test_response_evidence import routed, CURRENT, answer, chunks, run_content_loop


@pytest.mark.parametrize('resume', [True, False])
@pytest.mark.parametrize('host_limit', [None, 'explain'])
@pytest.mark.parametrize("scope", ["unknown", "file", "workspace"])
async def test_change_subject(monkeypatch, resume, host_limit, scope):
    from tests.test_resource_scope_continuity import grant
    from tests.test_chat_request_updates import setup
    from services.task_execution.contracts import TaskError

    text = '确认A，同时分析B。' if resume else '补充说明。'
    r, p, h, q = setup(text)
    rows = rr.context(r)['requests']
    previous = dict(rows[0], message_id=str(uuid4()), task_id=str(uuid4()), text_excerpt=WAIT)
    previous['resolution'] = dict(status='resolved', input_message_id=previous['message_id'],
        action_limit=dict(stage='explain', source=previous['message_id'], actor=q.user_id, thread=q.conversation_id))
    rows.append(previous)
    boundary = {"unknown": {}, "file": grant(paths=("orders.csv",)).as_dict(),
                "workspace": grant(directories=(".",)).as_dict()}[scope]
    p.execution_context = replace(p.execution_context, action_limit=host_limit,
                                  resource_access=boundary)
    r.chat_input_facts = window.chat_input(r, q, p.execution_context)
    assert window.chat_action_limit(r, q, p) == host_limit
    await check_analysis(monkeypatch, r, p, h, q, expected=int(host_limit is None and scope == "workspace"))
    assert previous['resolution']['action_limit']['stage'] == 'explain'
    assert rr.KEY not in r.checkpoint_base
    with pytest.raises(TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        rr.current_source(r, q, {**rr.context(r), 'requests': [previous]})


async def test_natural_explicit_save(monkeypatch):
    r, p, h, q = await routed(monkeypatch, 0, False, 'write', '保存为正式稿件。', deliveries=['document'])
    _, text, blocks = await answer(r, p, h, q, '已经保存成功。')
    assert '已经保存成功' not in text and blocks[-1]['content_incomplete']


@pytest.mark.parametrize('intent', ['generate', 'write'])
@pytest.mark.parametrize('limit,wait', [('explain', True), ('explain', False), ('read', False), ('partial_read', False)])
async def test_future_obligation(monkeypatch, intent, limit, wait):
    r, p, h, q = await routed(monkeypatch, 0, True, intent, WAIT, wait=wait, limit=limit,
        deliveries=['video', 'file'])
    await rr.select(r, q, p, dict(intent=intent, image_execution='requested' if intent=='generate' else 'not_requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=True)))
    assert window.action_limit(r, q) == limit
    sent = []
    async def model(**kwargs):
        sent.append(kwargs)
        names = {t['function']['name'] for t in kwargs['tools']}
        assert rr.RESPOND in names and 'save_task_text' not in names
        assert 'response_format' not in kwargs
        yield StreamChunk(content='先核对。', finish_reason='stop')
    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert (len(sent), totals.text, phase(r, q)) == (1, '先核对。', None)
    assert blocks[-1]['text'] == totals.text
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('operation', ['invalid', 'find_available_tools', rr.RESPOND, 'save_task_text'])
async def test_uncommitted_narrative(monkeypatch, operation):
    r, p, h, q = await routed(monkeypatch, 0, False, 'write', '请保存正式稿。')
    await rr.select(r, q, p, dict(intent='write', image_execution='not_requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=False)))
    ws = AsyncMock()
    sink = WebSocketExecutionSink(task_id=r.task_id, conversation_id=q.conversation_id,
        message_id=str(uuid4()), user_id=q.user_id, model_id='offline', websocket=ws,
        save_content=AsyncMock(), save_blocks=AsyncMock())
    claim = '正式稿已经保存成功'
    rounds = 0

    async def stream(**kwargs):
        nonlocal rounds
        rounds += 1
        if operation == content_tools.DISCOVER and rounds > 1:
            assert rounds == 2
            # Discovery returns a real tool receipt and leaves the model free to clarify.
            receipt, = [json.loads(m['content']) for m in p.messages if m['role'] == 'tool']
            assert receipt['ok'] and any(t['name'] == 'file_search' for t in receipt['tools'])
            args = dict(purpose='clarification', text='什么主题？')
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='clarify', name=rr.RESPOND,
                                                       arguments_delta=json.dumps(args))], finish_reason='tool_calls')
            return
        yield StreamChunk(content=claim)
        if operation in ('invalid', 'save_task_text'):
            for part in chunks(dict(text='原稿内容', **({'name': '无效字段'} if operation == 'invalid' else {}))):
                yield part
        else:
            args = dict(query='file_search') if operation == content_tools.DISCOVER else dict(purpose='clarification', text='什么主题？')
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='control', name=operation,
                                                       arguments_delta=json.dumps(args))], finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, stream, sink=sink)
    from services.handlers.chat.execution_engine import _build_replay_context, _initial_replay_blocks
    from services.task_execution.content_objects import catalog
    replay = _build_replay_context(p.messages, blocks, 1)
    assert claim not in str(_initial_replay_blocks(json.loads(json.dumps(replay))))
    assert ws.send_to_task_or_user.await_count
    assert claim not in str(ws.mock_calls)
    if operation == content_tools.DISCOVER:
        assert rounds == 2 and totals.text == '什么主题？'
        assert '什么主题？' in str(ws.mock_calls)
    assert len(catalog(r.task_execution_state)) == int(operation == 'save_task_text')
    if operation in ('invalid', 'save_task_text'):
        assert sum(b.get('text', '').count('原稿内容') for b in blocks) == 1
    assert claim not in totals.text and claim not in str(blocks)


@pytest.mark.parametrize('mode', ['other', 'proposal', 'required'])
async def test_single_effect_snapshot(monkeypatch, mode):
    from tests.test_request_completion_boundaries import accepted_image
    r, p, h, q = await routed(monkeypatch, 0, False, 'other' if mode == 'other' else 'generate',
        '请补充信息。' if mode == 'other' else '生成一张图。', deliveries=['image'] if mode == 'required' else [])
    probe = Mock(wraps=rr.current_image_effects)
    monkeypatch.setattr(rr, 'current_image_effects', probe)
    response = dict(text='请补充', purpose='clarification')
    reply = content_tools.response_text(r, q, [], response)
    assert ('尚未提交' in reply) if mode == 'required' else reply == '请补充'
    assert probe.call_count == 1
    if mode != 'other':
        accepted_image(r)
        assert '已受理' in content_tools.response_text(r, q, [], response)
        assert probe.call_count == 2


@pytest.mark.parametrize('formal', [True, False])
async def test_save_then_submit_without_target_repair(monkeypatch, formal):
    from jsonschema import Draft202012Validator
    from services.task_execution import content_objects as co
    from tests.test_prompt_items_delivery import delivery_document, TEXTS
    from services.task_execution.completion import image_progress

    r, p, h, q = await routed(monkeypatch, 0, True, 'write_then_submit_images',
        '先保存两套摄影方案再生成两张图。' if formal else '帮我写两套设计方案，然后按方案生成两张图片。',
        deliveries=['document', 'image'] if formal else ['image'])
    args = dict(document=delivery_document(TEXTS[:2]), continue_execution=True, show_content=True)
    rounds = []
    from services.tools.catalog import build_capability_catalog
    async def prepare(args, state, call_id, **kwargs):
        return args, [], None
    r.task_image_resource_resolver = SimpleNamespace(prepare_request=prepare)
    r.task_operation_store = SimpleNamespace(registry=build_capability_catalog())
    dispatched = []
    async def capture(calls, *unused, **kwargs):
        dispatched.extend(calls)
        return [(c, '离线未提交', True, '离线未提交') for c in calls]
    h._execute_tool_calls.side_effect = capture
    async def stream(**kwargs):
        rounds.append(kwargs)
        tools = {v['function']['name']: v['function']['parameters'] for v in kwargs['tools']}
        if len(rounds) == 1:
            Draft202012Validator(tools[co.SAVE]).validate(args)
            for chunk in chunks(args):
                yield chunk
        elif len(rounds) == 2:
            receipt = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role']=='tool'))
            assert receipt.get('ok'), receipt
            obj = receipt['object']
            assert len(obj['items']) == 2
            assert image_progress(r, q)['expected'] == 2
            for index, item in enumerate(obj['items']):
                source = dict(content_ref=obj['content_ref'], item_index=item['item_index'],
                              block_ids=[b['block_id'] for b in item['blocks']])
                image = dict(content_source=source)
                Draft202012Validator(tools['generate_image']).validate(image)
                yield StreamChunk(tool_calls=[ToolCallDelta(index=index, id=f'img{index}',
                    name='generate_image', arguments_delta=json.dumps(image))])
            yield StreamChunk(finish_reason='tool_calls')
        else:
            yield StreamChunk(content='未提交。', finish_reason='stop')
    await run_content_loop(r, p, h, q, stream)
    assert len(dispatched) == 2, [m.get('content') for m in p.messages if m['role']=='tool']
    assert all(c['name']=='generate_image' for c in dispatched)
    assert {json.loads(c['arguments'])['prompt'] for c in dispatched} == set(TEXTS[:2])
    assert r.task_execution_state.status != 'completed'


async def test_mixed_read_cost(monkeypatch):
    import sys
    from collections import Counter
    from services.handlers.chat_tool_mixin import ChatToolMixin
    from services.agent.tool_executor import ToolExecutor
    from tests.tool_runtime_support import IdentityDB
    from tests.test_model_directed_loop import execute, call
    from services.handlers.chat import execution_engine

    monkeypatch.setattr(execution_engine, 'compact_tool_context', AsyncMock())
    from services.tools.argument_validation import _decode_strict

    samples = []
    for stage, action in [(None, 'list'), ('read', 'list'), ('read', 'create')]:
        r, p, h, q, _ = await route(monkeypatch, '查看定时任务', stage)
        h.org_id = str(uuid4())
        h.db = IdentityDB(q.user_id, h.org_id)
        p.execution_context = replace(p.execution_context, org_id=h.org_id)
        from services.tools import build_legacy_catalog
        p.content_visible_tools = {'manage_scheduled_task':
            build_legacy_catalog().require('manage_scheduled_task').to_schema()['function']}
        from services.handlers.chat.execution_engine import _turn_registry
        p.execution_context = replace(p.execution_context, action_limit=stage)
        _turn_registry(p, r, q)
        host = ChatToolMixin()
        host.__dict__.update(vars(h))
        del host._execute_tool_calls
        handler = AsyncMock(return_value='已列出')
        monkeypatch.setattr(ToolExecutor, '_manage_scheduled_task', handler)
        counts = Counter()
        def observe(frame, event, arg):
            if event != 'call':
                return
            # Count strict parses, not consumers reading independent copies.
            if frame.f_code is _decode_strict.__code__:
                counts['strict'] += 1
            elif frame.f_code.co_name in ('resolve_action', 'build_legacy_catalog'):
                counts[frame.f_code.co_name] += 1
        previous = sys.getprofile()
        try:
            sys.setprofile(observe)
            await execute(r, p, host, q, [call('manage_scheduled_task', dict(action=action), 'c')])
        finally:
            sys.setprofile(previous)
        assert handler.await_count == int(action=='list'), (counts, p.messages[-1])
        samples.append(counts)
    assert samples[1] <= samples[0], samples
    assert samples[0] == Counter(resolve_action=5, strict=1, build_legacy_catalog=1), samples
    assert samples[1] == samples[0]
    assert samples[2] == Counter(resolve_action=1, strict=1), samples


@pytest.mark.parametrize('intent', ['write', 'write_then_submit_images'])
async def test_registration_cannot_grant_execution(monkeypatch, intent):
    from tests.test_prompt_items_delivery import delivery_document, TEXTS
    from tests.test_model_directed_loop import execute, call
    from services.task_execution import content_objects as co
    r, p, h, q = await routed(monkeypatch, 2, True, intent, '只保存两套方案，不要出图。',
                              deliveries=['document'])
    await execute(r, p, h, q, [call(co.SAVE, dict(document=delivery_document(TEXTS[:2]),
        continue_execution=True), 'register')])
    assert len(co.catalog(r.task_execution_state)) == 1
    assert rr.check_image_execution(r, q)
    assert phase(r, q) is None
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('status', ['accepted', 'uncertain', 'failed_after_dispatch'])
async def test_wait_reports_existing_effects(monkeypatch, status):
    from tests.test_request_completion_boundaries import accepted_image
    r, p, h, q = await routed(monkeypatch, 0, False, 'generate', WAIT, limit='explain')
    accepted_image(r)
    state = r.task_execution_state
    op, = state.operations
    if status != 'accepted':
        r.task_execution_state = state.model_copy(update={'operations': (
            op.model_copy(update={'status': status, 'receipt_ref': None}),)})
    reply = content_tools.response_text(r, q, [], dict(text='还需要什么？', purpose='clarification'))
    assert reply == '还需要什么？\n\n' + rr.image_status_reply(r, q)
    assert '尚未提交' not in reply and phase(r, q) is None


@pytest.mark.parametrize('mode,batches', [
    ('formal', [1]), ('formal', [2]), ('formal', [1, 1]),
    ('correct', []), ('correct_images', []), ('images', [2]),
    ('correct_current', []), ('correct_request', []), ('correct_request', [1]),
    ('close', [1]), ('close', [1, 1]), ('close_images', [1, 1]),
])
async def test_delivery_facts_through_gateway(monkeypatch, mode, batches):
    from jsonschema import Draft202012Validator
    from services.handlers.chat.execution_engine import _build_replay_context, _initial_replay_blocks
    from services.task_execution import content_objects as co, content_delivery
    from tests.test_prompt_items_delivery import delivery_document, TEXTS
    images = mode in ('images', 'correct_images', 'close_images')
    formal = mode != 'images'
    required = (['document'] if formal else []) + (['image'] if images else [])
    text = '写两套摄影方案，' + ('保存为正式稿件，' if formal else '') + ('按方案生成两张图片。' if images else '不要生图。')
    r, p, h, q = await routed(monkeypatch, 0, True, 'write_then_submit_images' if images else 'write',
                              text, deliveries=required)
    ws = AsyncMock()
    sink = WebSocketExecutionSink(task_id=r.task_id, conversation_id=q.conversation_id,
        message_id=str(uuid4()), user_id=q.user_id, model_id='offline', websocket=ws,
        save_content=AsyncMock(), save_blocks=AsyncMock())
    claim = '两张图片已全部生成。' if images else '正式稿已经保存成功。'
    steps = []
    if mode.startswith('correct'):
        steps.append((rr.SELECT, dict(intent='other', image_execution='not_requested',
            request_context=dict(target=CURRENT, focus='current_request', image_plan=False))))
    offset = 0
    for n in batches:
        steps.append((co.SAVE, dict(document=delivery_document(TEXTS[offset:offset+n]), show_content=True,
                                    delivery_complete=not mode.startswith('close'))))
        offset += n
    if mode.startswith('close') and offset == 2:
        steps.append((rr.RESPOND, None))
    seen = []
    async def stream(**kwargs):
        if seen:
            result = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role']=='tool'))
            assert result['ok'], result
            if seen[-1] == rr.SELECT:
                assert result['status'] == 'target_selected'
                current = window.action(r, q)
                assert current.request_context['deliveries'] == required
                assert current.image_count == 2
        if not steps:
            yield StreamChunk(content=claim, finish_reason='stop')
            return
        name, args = steps.pop(0)
        tools = {v['function']['name']: v['function']['parameters'] for v in kwargs['tools']}
        if name == rr.SELECT and mode in ('correct_current', 'correct_request'):
            mid = rr.context(r)['input_message_id']
            assert mid in json.dumps(kwargs['messages'])
            frame = args['request_context']
            frame['target'] = dict(CURRENT, source_message_id=mid)
            if mode == 'correct_request':
                frame.update(focus='selected_target', target=dict(kind='request', basis='explicit_reference',
                                                                 source_message_id=mid))
        if name == rr.RESPOND:
            args = tools[name]['examples'][0]
            assert args['purpose'] == 'finish_delivery'
        Draft202012Validator(tools[name]).validate(args)
        seen.append(name)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id=f'call{len(seen)}', name=name,
            arguments_delta=json.dumps(args, ensure_ascii=False))], finish_reason='tool_calls')
    _, blocks, totals = await run_content_loop(r, p, h, q, stream, sink=sink)
    assert not steps
    receipt = content_delivery.receipt(r, q)
    assert receipt['saved_item_count'] == sum(batches)
    restored = _initial_replay_blocks(json.loads(json.dumps(_build_replay_context(p.messages, blocks, 1))))
    assert claim not in str(ws.mock_calls) and claim not in totals.text and claim not in str(restored)
    h._execute_tool_calls.assert_not_awaited()
    if mode == 'close_images':
        assert receipt['state'] == 'complete' and phase(r, q)['remaining_items'] == 2
    if formal and sum(batches) == 2 and not images:
        assert receipt['state'] == 'complete'
        assert r.task_execution_state.status == 'completed'
    else:
        assert getattr(r.task_execution_state, 'status', None) != 'completed'
        assert phase(r, q)
        if formal and sum(batches) == 1:
            assert receipt['state'] == 'open' and 'finish_delivery' not in receipt['allowed_actions']
            assert not any(b.get('content_delivery_final') for b in restored)


@pytest.mark.parametrize('explicit_close', [False, True])
async def test_two_batches_then_images(monkeypatch, explicit_close):
    from jsonschema import Draft202012Validator
    from services.task_execution import content_objects as co
    from tests.test_prompt_items_delivery import delivery_document, TEXTS
    from services.tools.catalog import build_capability_catalog
    from services.task_execution.completion import image_progress

    r, p, h, q = await routed(monkeypatch, 0, True, 'write_then_submit_images',
        '分两批保存两套摄影方案，再按方案生成两张图。', deliveries=['document', 'image'])
    async def prepare(args, state, call_id, **kwargs):
        return args, [], None
    r.task_image_resource_resolver = SimpleNamespace(prepare_request=prepare)
    r.task_operation_store = SimpleNamespace(registry=build_capability_catalog())
    dispatched = []
    async def capture(calls, *unused, **kwargs):
        dispatched.extend(calls)
        return [(c, '离线未提交', True, '离线未提交') for c in calls]
    h._execute_tool_calls.side_effect = capture
    sampled = []
    refs = []
    async def stream(**kwargs):
        n = len(sampled)
        sampled.append(kwargs)
        tools = {v['function']['name']: v['function']['parameters'] for v in kwargs['tools']}
        if n and n <= 2 + explicit_close:
            receipt = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role']=='tool'))
            assert receipt['ok'], receipt
            if n <= 2:
                obj = receipt['object']
                item, = obj['items']
                refs.append(dict(content_ref=obj['content_ref'], item_index=item['item_index'],
                                 block_ids=[b['block_id'] for b in item['blocks']]))
            if n == 1:
                assert receipt['delivery']['remaining_items'] == 1
                assert 'finish_delivery' not in tools[rr.RESPOND]['properties']['purpose']['enum']
            if n == 2 + explicit_close:
                assert receipt['delivery']['state'] == 'complete'
                assert image_progress(r, q)['expected'] == 2
        if n < 2:
            args = dict(document=delivery_document([TEXTS[n]]), show_content=True,
                        delivery_complete=n == 1 and not explicit_close)
            calls = [(co.SAVE, args)]
        elif n == 2 and explicit_close:
            calls = [(rr.RESPOND, tools[rr.RESPOND]['examples'][0])]
        elif n == 2 + explicit_close:
            calls = [('generate_image', dict(content_source=ref)) for ref in refs]
        else:
            yield StreamChunk(content='未提交。', finish_reason='stop')
            return
        for i, (name, args) in enumerate(calls):
            Draft202012Validator(tools[name]).validate(args)
            yield StreamChunk(tool_calls=[ToolCallDelta(index=i, id=f'c{n}-{i}', name=name,
                              arguments_delta=json.dumps(args, ensure_ascii=False))])
        yield StreamChunk(finish_reason='tool_calls')
    await run_content_loop(r, p, h, q, stream)
    assert len(dispatched) == 2
    assert {json.loads(c['arguments'])['prompt'] for c in dispatched} == set(TEXTS[:2])
    assert r.task_execution_state.status != 'completed'


@pytest.mark.parametrize('intent', ['write', 'write_then_submit_images', 'other'])
async def test_one_execution_check_per_phase(monkeypatch, intent):
    import sys
    from collections import Counter
    from services.task_execution import completion
    from tests.test_response_evidence import REQUEST, TABLE

    r, p, h, q = await routed(monkeypatch, 0, True, intent, REQUEST)
    checks = {fn.__code__: fn.__name__ for fn in (
        completion.execution_required, completion.image_progress, rr.current_image_effects)}
    samples, active = [], []

    def observe(frame, event, arg):
        if frame.f_code is phase.__code__:
            if event == 'call':
                active.append(Counter())
            elif event == 'return':
                samples.append((frame.f_back.f_code.co_name, active.pop()))
        elif active and event == 'call' and frame.f_code in checks:
            active[-1][checks[frame.f_code]] += 1

    original = sys.getprofile()
    try:
        sys.setprofile(observe)
        count, text, _ = await answer(r, p, h, q, TABLE)
    finally:
        sys.setprofile(original)
    assert count == 1 and text == TABLE
    assert {'_run_loop', '_read_turn_impl'} <= {caller for caller, _ in samples}
    for _, calls in samples:
        assert calls['execution_required'] == calls['image_progress'] == 1
        assert calls['current_image_effects'] <= 1


async def test_stale_close_cannot_finish_one_of_two(monkeypatch):
    from tests.test_delivery_finish import finish_call, execute, call, delivery
    from tests.test_prompt_items_delivery import delivery_document, TEXTS

    r, p, h, q = await routed(monkeypatch, 0, True, 'write', '写两套摄影方案并保存正式稿。',
                              deliveries=['document'])
    blocks = await execute(r, p, h, q, [call('save_task_text', dict(
        document=delivery_document(TEXTS[:1]), show_content=True, delivery_complete=False), 'first')])
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    assert not json.loads(p.messages[-1]['content'])['ok']
    assert delivery.receipt(r, q)['state'] == 'open'
    assert phase(r, q)['remaining_items'] == 1


async def test_replaced_source_does_not_inherit_deliveries(monkeypatch):
    r, p, _, q = await routed(monkeypatch, 0, True, 'write', '写两套摄影方案并保存正式稿。',
                               deliveries=['document'])
    assert window.action(r, q).image_count == 2
    rr.context(r)['requests'][0]['source_sha256'] = 'b'*64
    result = await rr.select(r, q, p, dict(intent='other', image_execution='not_requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=False)))
    assert result['status'] == 'target_selected'
    current = window.action(r, q)
    assert not current.request_context.get('deliveries') and current.image_count is None


@pytest.mark.parametrize('kind,output', [('file', '导出 Word 文件'), ('video', '制作视频')])
@pytest.mark.parametrize('images', [True, False])
async def test_finish_preserves_other_pending_actions(monkeypatch, kind, output, images):
    from tests.test_delivery_finish import finish_call, execute, call, delivery
    from tests.test_prompt_items_delivery import delivery_document, TEXTS

    required = ['document', *(['image'] if images else []), kind]
    r, p, h, q = await routed(monkeypatch, 0, True, 'write_then_submit_images' if images else 'write',
        '保存两套摄影方案为正式稿，' + ('按方案生成两张图片，' if images else '') + '同时' + output,
        deliveries=required)
    blocks = []
    for n in range(2):
        await execute(r, p, h, q, [call('save_task_text', dict(
            document=delivery_document([TEXTS[n]]), show_content=True, delivery_complete=False), f'batch{n}')], blocks)
    assert delivery.receipt(r, q)['saved_item_count'] == 2
    await execute(r, p, h, q, [finish_call(r, q)], blocks)
    result = json.loads(p.messages[-1]['content'])
    assert result['code'] == 'CONTENT_DELIVERY_ACTION_REQUIRED'
    assert result['pending_action']['delivery_kind'] == kind
    assert 'next_tool' not in result['pending_action']
    assert delivery.is_open(r, q) and not r.task_execution_state.operations
