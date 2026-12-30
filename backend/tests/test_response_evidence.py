"""User-visible content and actual current obligations across checkpoints."""
import copy
import json

import pytest

from services.adapters.types import StreamChunk
from services.handlers.chat import content_tools
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution import save_parameter_repair as repair
from services.task_execution.content_completion import phase
from tests.test_chart_request_route import routed, CURRENT
from tests.test_content_objects import run_content_loop
from tests.test_model_directed_loop import execute
from tests.test_request_action_limit import route
from tests.test_save_parameter_repair import chunks, prompt_case, delivery_document
from tests.test_task_execution_model_bridge import call

REQUEST = '销售12万、退款2万、成本6万，请直接返回Markdown表格。'
TABLE = '|项目|金额（万元）|\n|---|---:|\n|销售|12|\n|退款|2|\n|成本|6|'
QUESTION = '只有退款金额，无法推算退款笔数。请提供退款笔数。'


async def answer(r, p, h, q, text):
    rounds = []

    async def model(**kwargs):
        rounds.append(kwargs)
        yield StreamChunk(content=text, finish_reason='stop')

    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    h._execute_tool_calls.assert_not_awaited()
    return len(rounds), totals.text, blocks


@pytest.mark.parametrize('revision', [0, 4])
@pytest.mark.parametrize(('intent', 'plan'), [('other', None), ('write', False), ('write', None)])
async def test_plain_table(monkeypatch, revision, intent, plan):
    r, p, h, q = await routed(monkeypatch, revision, plan, intent, REQUEST)
    count, text, blocks = await answer(r, p, h, q, TABLE)
    assert count == 1 and text == TABLE
    assert not any(b.get('content_incomplete') for b in blocks)
    assert phase(r, q) is None
    assert r.task_execution_state is None


@pytest.mark.parametrize('limit', ['explain', 'read', 'partial_read', None])
async def test_plan_vs_requested_file(monkeypatch, limit):
    r, p, h, q, _ = await route(monkeypatch, '先讲计划，等我确认。' if limit else '生成文件。', limit)
    plan = '先核对数据来源。'
    count, text, _ = await answer(r, p, h, q, plan)
    if limit:
        assert text == plan and count == 1
        assert not content_tools.requires_continued_delivery(q, r)
    else:
        assert '未交付文件' in text


@pytest.mark.parametrize('purpose', ['clarification', 'explanation'])
async def test_control_replay(monkeypatch, purpose):
    r, p, h, q = await routed(monkeypatch, 4, False, 'write', '退款两万元，能算出退款笔数吗？')
    await execute(r, p, h, q, [call(rr.RESPOND, dict(purpose=purpose, text=QUESTION), 'ask')])
    assert h._tool_result_stop_reason == QUESTION
    record = r.checkpoint_base['_request_response_v1']
    for old in [False, True]:
        if old:
            record.pop('rendered_text')
        before = copy.deepcopy(record)
        count, text, _ = await answer(r, p, h, q, '不应重采样')
        assert text == QUESTION and count == 0
        assert record == before


@pytest.mark.parametrize('structured', [False, True])
async def test_unknown_root_fields_cannot_be_repaired_by_changing_metadata(structured):
    r, p, h, q = await prompt_case()
    args = dict(document=delivery_document([TABLE])) if structured else dict(text=TABLE)
    args.update(name='表格', description='财务数据')
    rounds = []

    async def model(**kwargs):
        rounds.append(kwargs)
        if len(rounds) == 1:
            for chunk in chunks(args):
                yield chunk
        else:
            yield StreamChunk(content='不应改写正文', finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(rounds) == 1
    frozen = repair.read(r, q)
    assert frozen['status'] == 'blocked' and frozen['arguments'] == args
    assert repair.schema(r, q) is None
    feedback = json.loads(next(m['content'] for m in p.messages if m['role'] == 'tool'))
    assert not feedback['ok'] and 'allowed_repairs' not in feedback
    assert 'repair_parameters' not in str(feedback)
    assert TABLE in sink.text and TABLE in totals.text
    assert 'name' in blocks[-1]['text'] and 'description' in blocks[-1]['text']
    assert blocks[-1]['content_incomplete']
    assert not co.catalog(r.task_execution_state)


@pytest.mark.parametrize('save', [False, True])
async def test_explicit_draft_requires_actual_save(monkeypatch, save):
    r, p, h, q = await routed(monkeypatch, 0, False, 'write', REQUEST + '并保存为正式稿件。')
    await rr.select(r, q, p, dict(intent='write', image_execution='not_requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=False)))
    assert phase(r, q)['stage'] == 'author_required'
    if save:
        await execute(r, p, h, q, [call(co.SAVE, dict(text=TABLE), 'save')])
        assert json.loads(p.messages[-1]['content'])['ok']
        saved, = co.catalog(r.task_execution_state)
        assert saved['revision'] == 1
        assert phase(r, q) is None
    else:
        rounds, text, blocks = await answer(r, p, h, q, '保存成功。')
        assert rounds == 2 and blocks[-1]['content_incomplete']
        assert '尚未完整保存' in text and '图片' not in text
        assert '保存成功' not in text


@pytest.mark.parametrize('status', [None, 'accepted', 'uncertain', 'failed_after_dispatch'])
async def test_real_image_status_on_question_and_recovery(status):
    from tests.test_request_completion_boundaries import route_case, accepted_image
    r, p, h, q, _ = route_case(image_count=1)
    p.content_controls_available = True
    if status:
        accepted_image(r)
        state = r.task_execution_state
        op, = state.operations
        if status != 'accepted':
            r.task_execution_state = state.model_copy(update={
                'operations': (op.model_copy(update={'status': status, 'receipt_ref': None}),)})
    question = '海报需要哪种尺寸？'
    expected = rr.image_status_reply(r, q)
    assert {None: '尚未提交', 'accepted': '已受理', 'uncertain': '尚未确认',
            'failed_after_dispatch': '未全部成功'}[status] in expected
    await execute(r, p, h, q, [call(rr.RESPOND, dict(purpose='clarification', text=question), 'ask')])
    assert h._tool_result_stop_reason == question + '\n\n' + expected
    record = r.checkpoint_base['_request_response_v1']
    record.pop('rendered_text')
    rounds, text, _ = await answer(r, p, h, q, '不应重试')
    assert text == question + '\n\n' + expected and rounds == 0


@pytest.mark.parametrize('count', [1, 2])
async def test_selected_write_only_preserves_quantity(monkeypatch, count):
    from services.task_execution.request_window import action
    from tests.test_structured_skill_reply import block
    r, p, h, q = await routed(monkeypatch, 0, True, 'write', '给我做两套摄影方案。只写两套方案，不要生成。')
    assert action(r, q).image_count is None
    await rr.select(r, q, p, dict(intent='write', image_execution='not_requested',
        request_context=dict(target=CURRENT, focus='current_request', image_plan=True)))
    assert action(r, q).image_count == p.ecom_workflow.value.image_count == 2
    assert rr.check_image_execution(r, q)
    rounds = []

    async def model(**kwargs):
        rounds.append(kwargs)
        assert kwargs['tools'] == [] and not kwargs['enable_builtin_tools']
        assert kwargs['response_format']['json_schema']['schema']['properties']['items']['maxItems'] == 2
        items = [dict(title=t, blocks=[block(t + '，柔光摄影。')], materials=[]) for t in ['清晨', '傍晚'][:count]]
        yield StreamChunk(content=json.dumps(dict(items=items, shared_blocks=[])), finish_reason='stop')

    _, blocks, _ = await run_content_loop(r, p, h, q, model)
    assert len(rounds) == 1
    if count == 2:
        row, = co.catalog(r.task_execution_state)
        assert len(row['items']) == 2 and phase(r, q) is None
    else:
        assert not co.catalog(r.task_execution_state)
        assert blocks[-1]['content_incomplete']
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('revision', [0, 5])
@pytest.mark.parametrize('body', [TABLE, '与已显示表格不同的保存正文。'])
async def test_plain_table_precedes_rejected_registration(monkeypatch, structured, revision, body):
    r, p, h, q = await routed(monkeypatch, revision, False, 'write', REQUEST)
    args = dict(document=delivery_document([body])) if structured else dict(text=body)
    args.update(name='表格', description='销售金额')
    rounds = []

    async def model(**kwargs):
        rounds.append(kwargs)
        if len(rounds) == 1:
            for piece in [TABLE[:5], TABLE[5:19], TABLE[19:]]:
                yield StreamChunk(content=piece)
            for chunk in chunks(args):
                yield chunk
        else:
            yield StreamChunk(content='第二轮', finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(rounds) == 1
    assert repair.read(r, q)['arguments'] == args
    assert totals.text.count(TABLE) == sink.text.count(TABLE) == 1
    if body != TABLE:
        assert body not in totals.text and body not in sink.text
    assert sum(b.get('text', '').count(TABLE) for b in blocks) == 1
    assert 'name' in blocks[-1]['text'] and 'description' in blocks[-1]['text']
    assert blocks[-1]['content_incomplete']
    assert not co.catalog(r.task_execution_state)


@pytest.mark.parametrize('change', ['source', 'version', 'ordinary'])
async def test_draft_quantity_does_not_transfer(monkeypatch, change):
    from uuid import uuid4
    from services.task_execution.request_window import action
    r, p, h, q = await routed(monkeypatch, 0, True, 'write', '只写两套摄影方案。')
    frame = dict(target=CURRENT, focus='current_request', image_plan=True)
    choice = dict(intent='write', image_execution='not_requested', request_context=frame)
    await rr.select(r, q, p, choice)
    assert action(r, q).image_count == 2
    if change == 'source':
        old = str(uuid4())
        rr.context(r)['requests'].append(dict(message_id=old, root_task_id=str(uuid4()),
            source_sha256='b'*64, images=[], text_excerpt='历史方案。'))
        frame.update(focus='selected_target', target=dict(kind='request', basis='explicit_reference',
                                                         source_message_id=old))
    elif change == 'version':
        rr.context(r)['requests'][0]['source_sha256'] = 'b'*64
    else:
        choice['intent'] = 'other'
        frame['image_plan'] = False
    await rr.select(r, q, p, choice)
    assert action(r, q).image_count is p.ecom_workflow.value.image_count is None
    assert rr.check_image_execution(r, q)


@pytest.mark.parametrize('order', ['first', 'last', 'repairable'])
async def test_repair_scope_independent_of_public_issue_limit(order):
    from tests.test_prompt_items_delivery import TEXTS
    r, p, h, q = await prompt_case()
    doc = delivery_document(TEXTS[:2])
    doc['items'][0]['options'] = {f'type_{n}': 'bad' for n in range(18)}
    doc['items'][1]['options'] = {'resolution': 'bad'}
    args = {'document': doc}
    if order == 'first':
        args = {'description': '额外描述', **args}
    if order == 'last':
        args['description'] = '额外描述'
    rounds = []
    paths = ['/document/items/0/options', '/document/items/1/options']

    async def model(**kwargs):
        rounds.append(kwargs)
        if len(rounds) == 1:
            wire = args
        else:
            assert order == 'repairable' and len(rounds) == 2
            receipt = json.loads(next(m['content'] for m in p.messages if m['role'] == 'tool'))
            assert set(receipt['allowed_repairs']) == set(paths)
            wire = {'repair': {'proposal_ref': receipt['proposal_ref'], 'patches': [
                dict(op='set', path=path, value=dict(aspect_ratio='3:4', resolution='2K')) for path in paths]}}
        for chunk in chunks(wire):
            yield chunk

    sink, blocks, _ = await run_content_loop(r, p, h, q, model)
    feedback = json.loads(next(m['content'] for m in p.messages if m['role'] == 'tool'))
    assert len(feedback['issues']) == 16
    if order == 'repairable':
        from tests.test_content_objects import ref
        row, = co.catalog(r.task_execution_state)
        _, saved, _ = co.load(r.task_execution_state, ref(row))
        assert [item.options['resolution'] for item in saved.items] == ['2K', '2K']
        assert len(rounds) == 2
    else:
        assert len(rounds) == 1 and repair.read(r, q)['status'] == 'blocked'
        assert 'description' in blocks[-1]['text']
        assert not co.catalog(r.task_execution_state)
    assert all(sink.text.count(text) == 1 for text in TEXTS[:2])


def test_validation_reports_only_actual_errors_and_keeps_public_limit():
    from services.tools.argument_validation import _issues

    schema = {'type': 'object', 'properties': {
        'choice': {'oneOf': [{'type': 'integer'}, {'type': 'string'}]},
        'number': {'anyOf': [{'type': 'null'}, {'type': 'integer'}]},
        'guard': {'not': {'const': False}},
        'values': {'type': 'array', 'items': {'$ref': '#/$defs/positive'}}},
        '$defs': {'positive': {'type': 'integer', 'minimum': 1}},
        'if': {'required': ['absent']}, 'then': {'required': ['ignored']},
        'else': {'required': ['choice']}, 'additionalProperties': False}
    raw = {'choice': 'yes', 'number': 1, 'guard': True, 'values': [0] * 20,
           'values[0].extra': 'one literal key'}
    seen = []
    public = _issues(raw, schema, on_issue=seen.append)
    assert public == _issues(raw, schema) and len(public) == 16
    assert seen == [('values', index) for index in range(20)] + [('values[0].extra',)]


async def test_restored_route_without_input_cannot_release_wait(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
    from services.task_execution.request_window import action_limit

    r, p, h, q, rows = await route(monkeypatch, '先说计划，等待确认。', 'explain')
    source = rows[0]
    source['resolution'] = r.checkpoint_base.pop(rr.KEY)
    new_id = str(uuid4())
    rows.insert(0, dict(message_id=new_id, source_sha256='c'*64, text_excerpt='继续。'))
    rr.context(r)['input_message_id'] = new_id
    r.task_id = str(uuid4())
    q = replace(q, task_id=r.task_id, context_anchor=SimpleNamespace(input_message_id=new_id, base_revision=9))
    w = object.__new__(EcommerceWorkflow)
    w.runtime, w.request, w.previous = r, q, None
    w.save = AsyncMock()
    w.route = dict(kind='ordinary_image', intent='other', action_limit='resume', request_context=dict(
        focus='selected_target', target=dict(kind='request', basis='explicit_reference',
                                             source_message_id=source['message_id'])))
    await w.identify()
    assert action_limit(r, q) == 'explain'


@pytest.mark.parametrize('tool,notice', [
    ('code_execute', '本轮未交付文件。'), ('generate_video', '本轮未提交视频任务。')])
@pytest.mark.parametrize('attempted', [True, False])
async def test_delivery_claim_never_reaches_public_stream(monkeypatch, tool, notice, attempted):
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from services.handlers.chat.execution_engine import _build_replay_context, _initial_replay_blocks
    from services.handlers.chat.execution_sink import WebSocketExecutionSink

    r, p, h, q = await routed(monkeypatch, 0, False, 'other', '按方案交付成品', deliveries=['file' if tool == 'code_execute' else 'video'])
    ws = AsyncMock()
    sink = WebSocketExecutionSink(task_id=r.task_id, conversation_id=q.conversation_id,
        message_id=str(uuid4()), user_id=q.user_id, model_id='offline', websocket=ws,
        save_content=AsyncMock(), save_blocks=AsyncMock())
    original = {'type': 'text', 'text': TABLE, 'content_delivery_final': True}
    blocks = [original.copy()]
    if attempted:
        blocks.append({'type': 'tool_step', 'tool_name': tool, 'status': 'error'})
        notice = '本轮尚未核实' + ('视频' if tool == 'generate_video' else '文件') + '的交付状态。'
    async def stream(**kwargs):
        yield StreamChunk(content='Something incredible: ')
        assert 'incredible' not in str(ws.mock_calls)
        yield StreamChunk(content='your download is ready. https://invalid.example/report', finish_reason='stop')
    _, blocks, totals = await run_content_loop(r, p, h, q, stream, blocks=blocks, sink=sink)
    restored = _initial_replay_blocks(json.loads(json.dumps(_build_replay_context(p.messages, blocks, 1))))
    assert restored[0] == original
    assert sink.text == totals.text == notice
    assert [b['text'] for b in restored if b['type'] == 'text'] == [TABLE, notice]
    assert 'incredible' not in str(ws.mock_calls) and 'invalid.example' not in str(ws.mock_calls)
    h._execute_tool_calls.assert_not_awaited()
    from services.task_execution.content_delivery import input_revision
    private = json.loads(json.dumps(content_tools.checkpoint_state(r)))['unverified_narrative']
    assert private['input_revision'] == input_revision(r, q)
    assert set(private['rounds'].values()) == {'Something incredible: your download is ready. https://invalid.example/report'}
    assert 'incredible' not in str(p.messages)


@pytest.mark.parametrize('tool,kind', [('code_execute', 'file'), ('generate_video', 'video')])
async def test_published_delivery_keeps_business_text(monkeypatch, tool, kind):
    r, p, h, q = await routed(monkeypatch, 0, False, 'other', '交付并说明计算结果', deliveries=[kind])
    if kind == 'video':
        p.video_acceptance_by_task = {'native': 'new'}
    artifact = dict(type=kind, url='https://example.invalid/artifact')
    async def model(**kwargs):
        yield StreamChunk(content=TABLE, finish_reason='stop')
    sink, blocks, totals = await run_content_loop(r, p, h, q, model, blocks=[artifact.copy()])
    assert sink.text == totals.text == TABLE
    assert blocks[0] == artifact and [b['text'] for b in blocks if b['type'] == 'text'] == [TABLE]
    assert 'unverified_narrative' not in content_tools.checkpoint_state(r)


@pytest.mark.parametrize('purpose', ['clarification', 'explanation'])
async def test_delivery_preserves_independent_control_text(monkeypatch, purpose):
    r, p, h, q = await routed(monkeypatch, 0, False, 'other', '退款明细导出为文件', deliveries=['file'])
    await execute(r, p, h, q, [call(rr.RESPOND, dict(purpose=purpose, text=QUESTION), 'need-info')])
    assert h._tool_result_stop_reason == QUESTION
    assert r.checkpoint_base['_request_response_v1']['rendered_text'] == QUESTION
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('semantic', [True, False])
async def test_accepted_video_and_missing_file_have_distinct_receipts(monkeypatch, semantic):
    r, p, h, q = await routed(monkeypatch, 0, False, 'other', '制作视频并导出文档',
                              deliveries=['video', 'file'])
    r.skill_coordination = semantic
    p.video_acceptance_by_task = {'id': 'new'}
    p.delivery_receipts = {'generate_video'}
    mixed = TABLE + '\nBoth outputs are downloadable now.'
    count, text, blocks = await answer(r, p, h, q, mixed)
    assert text == '本轮未交付文件。\n\n视频任务本轮已受理。'
    assert [b['text'] for b in blocks if b['type'] == 'text'] == [text]
    assert set(content_tools.checkpoint_state(r)['unverified_narrative']['rounds'].values()) == {mixed}


@pytest.mark.parametrize('tool', ['code_execute', 'generate_video'])
async def test_saved_body_and_private_narrative_survive_checkpoint(monkeypatch, tool):
    import json
    from jsonschema import Draft202012Validator
    from services.handlers.chat.execution_engine import _initial_replay_blocks
    from services.task_execution.content_delivery import input_revision

    r, p, h, q = await routed(monkeypatch, 0, False, 'write', '保存核算结果，另交付成品',
                               deliveries=['document', 'file' if tool == 'code_execute' else 'video'])
    samples = []
    async def save(point, payload):
        samples.append(copy.deepcopy(payload))
        return {'outcome': 'saved'}
    r._replay_checkpoint_callback = save
    mixed = '毛利还需扣除运费。成品已经交付，请查收。'
    rounds = []
    async def model(**kwargs):
        assert mixed not in str(kwargs['messages'])
        rounds.append(kwargs)
        if len(rounds) == 1:
            args = dict(document=delivery_document([TABLE]), show_content=True, continue_execution=True)
            tools = {t['function']['name']: t['function']['parameters'] for t in kwargs['tools']}
            Draft202012Validator(tools[co.SAVE]).validate(args)
            for chunk in chunks(args):
                yield chunk
        else:
            yield StreamChunk(content=mixed[:8])
            yield StreamChunk(content=mixed[8:], finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, model)
    checkpoint = json.loads(json.dumps(samples[-1]))
    assert checkpoint['checkpoint_kind'] == 'commit_ready'
    assert checkpoint['_task_execution']['status'] == 'partial'
    archive = checkpoint[content_tools.STATE]['unverified_narrative']
    assert archive['input_revision'] == input_revision(r, q)
    assert list(archive['rounds'].values()) == [mixed] * (len(rounds)-1)
    assert len(rounds) > 1
    replay = _initial_replay_blocks(checkpoint)
    for output in [blocks, replay, checkpoint['result_content']]:
        assert str(output).count('项目') == 1
    for output in [sink.text, totals.text, blocks, replay, checkpoint['result_content'], checkpoint['messages']]:
        assert '成品已经交付' not in str(output)
    assert len(co.catalog(r.task_execution_state)) == 1
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('tool', ['generate_video', 'code_execute'])
@pytest.mark.parametrize('status', ['reserved', 'uncertain', 'failed_after_dispatch'])
def test_recovered_operation_without_visible_tool_step(tool, status):
    from types import SimpleNamespace
    op = SimpleNamespace(owner_task_id='now', tool_name=tool, status=status, receipt_ref=None)
    runtime = SimpleNamespace(task_id='now', task_execution_state=SimpleNamespace(operations=[op]))
    from services.tools import build_legacy_catalog
    kind = 'file' if tool == 'code_execute' else 'video'
    prepared = SimpleNamespace(delivery_candidates=build_legacy_catalog().delivery_candidates([kind]))
    assert content_tools.delivery_evidence(runtime, prepared, [], kind) == (None, True)
    step = dict(type='tool_step',tool_name=tool,tool_call_id='chart',status='completed',emitted_kinds=['chart'])
    assert content_tools.delivery_evidence(runtime, prepared, [step], kind) == (None, True)
    op.status, op.invocation_id = 'completed', 'different'
    assert content_tools.delivery_evidence(runtime, prepared, [step], kind) == (None, True)
    op.owner_task_id = 'previous'
    assert content_tools.delivery_evidence(runtime, prepared, [], kind) == (None, False)


async def test_private_narrative_is_scoped_to_original_input(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from uuid import uuid4
    r, p, h, q = await routed(monkeypatch, 0, False, 'other', '导出报告', deliveries=['file'])
    await answer(r, p, h, q, TABLE + '报告已导出。')
    first = content_tools.checkpoint_state(r)['unverified_narrative']
    new = replace(q, context_anchor=SimpleNamespace(input_message_id=str(uuid4()), base_revision=1))
    content_tools.retain_delivery_narrative(r, new, 3, '第二份报告')
    latest = content_tools.checkpoint_state(r)['unverified_narrative']
    assert first['input_revision'] != latest['input_revision']
    assert latest['rounds'] == {'3': '第二份报告'}


@pytest.mark.parametrize('cut,complete', [(1,True),(9,True),(235,True),(236,True),(235,False)])
async def test_stream_and_replay_keep_exact_provider_body(monkeypatch,cut,complete):
    from services.handlers.chat.execution_engine import _build_replay_context, _initial_replay_blocks
    r,p,h,q = await routed(monkeypatch,4,False,'write',REQUEST)
    body = '甲'*225 + '\n' + TABLE
    expected = body if complete else body[:cut]
    async def model(**kwargs):
        yield StreamChunk(content=expected[:cut])
        yield StreamChunk(content=expected[cut:],finish_reason='stop')
    sink,blocks,totals = await run_content_loop(r,p,h,q,model)
    replay = _initial_replay_blocks(json.loads(json.dumps(_build_replay_context(p.messages,blocks,1))))
    assert sink.text == totals.text == expected
    for parts in (blocks,replay):
        assert ''.join(part['text'] for part in parts if part['type']=='text') == expected
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('declared,enabled', [(True,True), (True,False), (False,True)])
async def test_second_file_provider_is_only_a_candidate(monkeypatch, declared, enabled):
    from dataclasses import replace
    from services import tools
    from services.tools import ToolAvailability

    r,p,h,q = await routed(monkeypatch,0,None,'other','把结果导出成文件。',deliveries=['file'])
    registry = tools.build_legacy_catalog()
    base = registry.require('code_execute')
    schema = base.to_schema()
    name = 'alternate_export'
    schema['function']['name'] = name
    registry.register(replace(base,name=name,handler_key=name,schema=schema,core=False,
        legacy_validation_schema=None,capability='offline.export',
        availability=ToolAvailability(feature_flags=('offline_export',)),
        delivery_kinds=('file',) if declared else ()))
    from tests.tool_runtime_support import install_test_catalog
    install_test_catalog(monkeypatch, registry)
    p.execution_context = replace(p.execution_context,feature_flags={
        **p.execution_context.feature_flags,'offline_export':enabled})
    async def model(**kwargs):
        offered = {tool['function']['name'] for tool in kwargs['tools']}
        assert (name in offered) == (declared and enabled)
        assert 'code_execute' in offered
        yield StreamChunk(content='已导出。',finish_reason='stop')
    _,_,totals = await run_content_loop(r,p,h,q,model)
    assert totals.text == '本轮未交付文件。'
    h._execute_tool_calls.assert_not_awaited()
    attempt = {'type':'tool_step','tool_name':name,'status':'completed'}
    status = content_tools.delivery_evidence(r,p,[attempt], 'file')
    assert status == (None, declared)
    assert content_tools.delivery_evidence(r,p,[attempt,{'type':'file','url':'https://example.invalid/result'}],
                                           'file') == ('published',True)


@pytest.mark.parametrize('same_task', [True, False])
async def test_legacy_window_is_read_only_and_repair_is_not_repeated(same_task):
    from services.task_execution import request_window
    from tests.test_content_objects import registered
    from dataclasses import replace
    from types import SimpleNamespace
    from uuid import uuid4
    r,p,h,q,_ = await registered()
    q = replace(q,context_anchor=SimpleNamespace(input_message_id=uuid4()),
                params={'_ecom_workflow':dict(intent='other',request_context=dict(deliveries=['code_execute']))})
    old = copy.deepcopy(q.params)
    r.checkpoint_base[content_tools.STATE] = {'task_id':str(r.task_id if same_task else uuid4()), 'delivery_call_repairs':['code_execute']}
    assert request_window.projection(r,q)['request_context']['deliveries'] == ['file']
    count,text,_ = await answer(r,p,h,q,'文件已经生成。')
    assert (count,text) == (1 if same_task else 2,'本轮未交付文件。')
    assert q.params == old
