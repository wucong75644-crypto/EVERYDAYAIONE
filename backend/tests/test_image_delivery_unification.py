"""New authenticated generation, original-operation recovery and visible delivery."""
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.agent.agent_result import AgentResult
from services.handlers.chat import content_tools
from services.handlers.chat.image_argument_correction import ImageArgumentCorrection
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.image_delivery import result_kind, project_existing_messages
from services.task_execution.reducer import digest, reserve_operation, record_operation
from services.task_execution.request_window import input_revision
from services.task_execution.model_directed import record_calls
from services.task_execution.direct_loop import bind_image_recipes, duplicate_image_plan_items
from services.task_execution.image_binding import bind_image_call
from services.tools import ToolCall
from services.tools.catalog import build_capability_catalog
from tests.test_content_objects import registered, ref, semantic_request
from tests.test_task_execution_model_bridge import call


@pytest.mark.parametrize('kind', ['accepted', 'delivered_existing', 'rejected', 'uncertain'])
def test_image_results_have_one_meaning_for_correction_and_receipt(kind):
    metadata = {'accepted': kind == 'accepted', 'task_id': str(uuid4())}
    if kind == 'delivered_existing':
        metadata.update(reused=True, completed=True)
    result = AgentResult('真实回执', metadata=metadata)
    if kind == 'uncertain':
        result = SimpleNamespace(execution=SimpleNamespace(status='uncertain'), metadata=metadata)
    assert result_kind(result) == kind
    block = {'type': 'tool_step', 'tool_name': 'generate_image', 'tool_call_id': 'image'}
    guard = ImageArgumentCorrection([block])
    guard.observe([(call('generate_image', {'prompt': '真实原文'}, 'image'), result, False, '真实回执')])
    assert bool(guard.stop_message) == (kind == 'rejected')
    assert not guard.pending


def project_row(mock_db, *, fault=None):
    original = str(uuid4()); task = str(uuid4())
    part = {'type': 'image', 'task_id': task, 'url': 'https://media.test/original',
            'width': 1024, 'height': 1024, 'workspace_path': '原图.png'}
    source = {'id': original, 'conversation_id': 'conv', 'role': 'assistant', 'status': 'completed',
              'content': [copy.deepcopy(part)]}
    task_row = {'id': task, 'type': 'image', 'status': 'completed', 'conversation_id': 'conv', 'assistant_message_id': original}
    if fault == 'foreign': task_row['conversation_id'] = 'other'
    if fault == 'unpublished': task_row['status'] = 'processing'
    if fault == 'different': source['content'][0]['url'] += '/changed'
    if fault == 'duplicate': source['content'].append(copy.deepcopy(part))
    mock_db.set_table_data('tasks', [task_row])
    mock_db.set_table_data('messages', [source])
    rows = [{'id': 'redisplay', 'role': 'assistant', 'content': [part], 'generation_params': {}}]
    return rows, original


@pytest.mark.parametrize('fault', [None, 'foreign', 'unpublished', 'different', 'duplicate'])
def test_old_inline_images_only_use_thumbnails_after_original_source_proof(mock_db, fault):
    rows, original = project_row(mock_db, fault=fault)
    before = copy.deepcopy(rows)
    result = project_existing_messages(mock_db, rows, 'conv')
    assert rows == before
    if fault:
        assert result == rows
    else:
        assert result[0]['content'][0] == {**rows[0]['content'][0],
            'image_presentation': 'existing_image', 'source_message_id': original, 'source_content_index': 0}


async def completed_plan():
    r, p, h, q, row = await registered()
    registry = build_capability_catalog()
    reference = ref(row, 3)
    args, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, reference)
    raw = call('generate_image', args, 'previous-image')
    r.task_execution_state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall(raw['id'], raw['name'], args)], registry, input_sha256=digest(['previous-input']))
    r.task_image_resource_resolver = SimpleNamespace(prepare_request=AsyncMock(return_value=(args, [], None)))
    r.task_execution_state, errors = await bind_image_recipes(r, [raw], registry)
    assert not errors
    binding = bind_image_call(r.task_execution_state, ToolCall(raw['id'], raw['name'], args), registry)
    state, operation, _ = reserve_operation(r.task_execution_state,
        expected_revision=r.task_execution_state.revision, step_id=binding.step_id,
        capability='platform.generate_image', effect_key=binding.effect_key, effect_version=binding.effect_version,
        arguments=args, owner_task_id=r.task_id, invocation_id=raw['id'])
    state = record_operation(state, operation.id, owner_task_id=r.task_id, status='accepted', receipt_ref=f'task:{uuid4()}')
    r.task_execution_state = record_operation(state, operation.id, owner_task_id=r.task_id,
        status='completed', receipt_ref=state.operations[-1].receipt_ref)
    assert co.content_image_receipts(r.task_execution_state)[(row['artifact_id'], 3)]['status'] == 'completed'
    return r, p, h, q, row, args


async def test_new_customer_request_uses_new_variant_without_changing_saved_text_or_materials():
    from schemas.message import TextPart
    r, _, _, q, row, baseline = await completed_plan()
    mid = str(uuid4())
    q = semantic_request(replace(q, content=[TextPart(text='第三个做成一张图，正方形，一千就行。')],
        context_anchor=SimpleNamespace(input_message_id=mid, base_revision=9)), 'execute_saved')
    r.checkpoint_base[rr.KEY] = {'input_revision': input_revision(r, q), 'execution_task_id': str(r.task_id), 'target': {'kind': 'current'}}
    before = co.catalog(r.task_execution_state)
    selected, args = content_tools.bind_image_selection(r, q, r.task_execution_state, ref(row, 3))
    assert args == {'variant_id': f'regenerate:{mid}'}
    compiled, _ = co.compile_input(r.task_execution_state, 'generate_image', args, selected)
    assert compiled['prompt'] == baseline['prompt']
    assert compiled['references'] == baseline['references']
    assert compiled['variant_id'] != baseline['variant_id']
    assert co.catalog(r.task_execution_state) == before
    registry = build_capability_catalog()
    fresh = call('generate_image', compiled, 'fresh')
    r.task_execution_state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall(fresh['id'], fresh['name'], compiled)], registry, input_sha256=digest([]))
    r.task_image_resource_resolver.prepare_request.return_value = compiled, [], None
    r.task_execution_state, errors = await bind_image_recipes(r, [fresh], registry)
    assert not errors and not duplicate_image_plan_items(r.task_execution_state, [fresh])


async def test_confirmation_slot_distinguishes_completed_prior_input_from_current_retry():
    from services.task_execution.contracts import TaskError
    r, _, _, _, _, baseline = await completed_plan()
    registry = build_capability_catalog()
    previous = next(b for b in r.task_execution_state.call_bindings if b.call_id == 'previous-image')
    slot = 'object-' + 'a' * 32 + ':3'
    r.task_execution_state = r.task_execution_state.model_copy(update={'call_bindings': tuple(
        b.model_copy(update={'media_slot': slot}) if b == previous else b for b in r.task_execution_state.call_bindings)})
    args = {**baseline, 'variant_id': f'regenerate:{uuid4()}'}
    new = ToolCall('fresh', 'generate_image', args)
    updated = record_calls(r.task_execution_state, r.task_bootstrap, [new], registry,
        input_sha256=digest(['new']), media_slots={'fresh': slot})
    assert next(b for b in updated.call_bindings if b.call_id == 'fresh').step_id != previous.step_id
    with pytest.raises(TaskError, match='RESULT_REUSE_REQUIRED'):
        record_calls(r.task_execution_state, r.task_bootstrap, [new], registry,
            input_sha256=digest(['previous-input']), media_slots={'fresh': slot})


async def test_same_input_completed_call_keeps_identity_when_model_changes_call_id():
    from schemas.message import TextPart
    r, _, _, q, row, baseline = await completed_plan()
    r.task_direct_seen = {'previous-input'}
    q = semantic_request(replace(q, content=[TextPart(text='第三个做成一张图。')]), 'execute_saved')
    r.checkpoint_base[rr.KEY] = {'input_revision': input_revision(r, q), 'execution_task_id': str(r.task_id), 'target': {'kind': 'current'}}
    selected, args = content_tools.bind_image_selection(r, q, r.task_execution_state, ref(row, 3))
    assert args == {}
    compiled, _ = co.compile_input(r.task_execution_state, 'generate_image', args, selected)
    assert compiled == baseline
    state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall('changed-call-id', 'generate_image', compiled)], build_capability_catalog(),
        input_sha256=digest(['previous-input']))
    old = next(b for b in state.call_bindings if b.call_id == 'previous-image')
    new = next(b for b in state.call_bindings if b.call_id == 'changed-call-id')
    retry = call('generate_image', compiled, 'changed-call-id')
    r.task_execution_state = state
    r.task_image_resource_resolver.prepare_request.return_value = compiled, [], None
    r.task_execution_state, errors = await bind_image_recipes(r, [retry], build_capability_catalog())
    assert not errors
    assert duplicate_image_plan_items(r.task_execution_state, [retry])
    assert len(r.task_execution_state.operations) == 1


async def test_current_sibling_receipt_does_not_prevent_new_generation_of_completed_slot():
    from schemas.message import TextPart
    r, _, _, q, row, _ = await completed_plan()
    registry = build_capability_catalog()
    q = semantic_request(replace(q, content=[TextPart(text='第一个和第三个各做一张图。')],
        context_anchor=SimpleNamespace(input_message_id=str(uuid4()), base_revision=9)), 'execute_saved')
    r.checkpoint_base[rr.KEY] = {'input_revision': input_revision(r, q), 'execution_task_id': str(r.task_id), 'target': {'kind': 'current'}}
    sibling, _ = co.compile_input(r.task_execution_state, 'generate_image', {}, ref(row, 1))
    raw = call('generate_image', sibling, 'sibling')
    r.task_execution_state = record_calls(r.task_execution_state, r.task_bootstrap,
        [ToolCall(raw['id'], raw['name'], sibling)], registry, input_sha256=digest([]))
    r.task_image_resource_resolver.prepare_request.return_value = sibling, [], None
    r.task_execution_state, errors = await bind_image_recipes(r, [raw], registry)
    assert not errors
    binding = bind_image_call(r.task_execution_state, ToolCall(raw['id'], raw['name'], sibling), registry)
    state, operation, _ = reserve_operation(r.task_execution_state,
        expected_revision=r.task_execution_state.revision, step_id=binding.step_id,
        capability='platform.generate_image', effect_key=binding.effect_key, effect_version=binding.effect_version,
        arguments=sibling, owner_task_id=r.task_id, invocation_id=raw['id'])
    r.task_execution_state = record_operation(state, operation.id, owner_task_id=r.task_id,
        status='accepted', receipt_ref=f'task:{uuid4()}')
    _, args = content_tools.bind_image_selection(r, q, r.task_execution_state, ref(row, 3))
    assert args == {'variant_id': f'regenerate:{q.context_anchor.input_message_id}'}


@pytest.mark.parametrize('receipt', [True, False])
async def test_prose_chunks_stream_after_native_receipt_but_never_before(receipt):
    from schemas.message import TextPart
    from services.adapters.types import StreamChunk
    from services.handlers.chat.execution_engine import _read_turn
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    r, p, _, q, _, _ = await completed_plan()
    r.task_direct_seen = {'previous-input'} if receipt else {'unsubmitted-input'}
    q = semantic_request(replace(q, content=[TextPart(text='第三个做成一张图。')]), 'execute_saved')
    r.checkpoint_base[rr.KEY] = {'input_revision': input_revision(r, q), 'execution_task_id': str(r.task_id), 'target': {'kind': 'current'}}
    p.image_receipt_seen = receipt
    p.stream_kwargs = {}
    sink = CollectingExecutionSink(); chunks = ['第三个方案已经开始做了。', '图片会显示在这里。']
    observed = []
    async def stream(**kwargs):
        for i, chunk in enumerate(chunks):
            yield StreamChunk(content=chunk)
            observed.append(sink.text)
            assert sink.text == (''.join(chunks[:i+1]) if receipt else '')
        yield StreamChunk(finish_reason='stop')
    p.adapter.stream_chat = stream
    totals = StreamTotals()
    await _read_turn(p, [], r.cancellation_event, sink, totals, [], r, request=q)
    assert len(observed) == 2
    if receipt:
        assert sink.text == totals.text == ''.join(chunks)


def test_unattested_legacy_media_id_cannot_break_conversation_reads(mock_db):
    rows = [{'id': 'legacy', 'role': 'assistant', 'generation_params': None,
             'content': [{'type': 'image', 'task_id': 'vendor-old-id', 'url': 'old'}]}]
    def no_query(*args, **kwargs):
        raise AssertionError('Unverified legacy IDs must not reach the database')
    mock_db.table = no_query
    assert project_existing_messages(mock_db, rows, 'conv') == rows


async def test_same_input_new_saved_version_cannot_upgrade_completed_slot_to_new_generation():
    from schemas.message import TextPart
    r, _, _, q, row, _ = await completed_plan()
    r.task_direct_seen = {'previous-input'}
    q = semantic_request(replace(q, content=[TextPart(text='第三个做成一张图。')],
        context_anchor=SimpleNamespace(input_message_id=str(uuid4()), base_revision=9)), 'execute_saved')
    r.checkpoint_base[rr.KEY] = {'input_revision': input_revision(r, q), 'execution_task_id': str(r.task_id), 'target': {'kind':'current'}}
    r.task_execution_state, _, _, _ = co.save(r, call(co.SAVE, {'base': ref(row, 3), 'updates': [
        {'item_index':3, 'item':{'options':{'aspect_ratio':'1:1','resolution':'1K'}}}]}, 'same-input-version'),
        build_capability_catalog())
    current = co.catalog(r.task_execution_state)[-1]
    assert current['artifact_id'] != row['artifact_id']
    _, args = content_tools.bind_image_selection(r, q, r.task_execution_state, ref(current, 3))
    assert args == {}


async def test_model_sees_actual_current_visual_inputs_as_public_refs_not_stale_view_history():
    from schemas.message import TextPart
    from services.adapters.types import StreamChunk
    from services.handlers.chat.execution_engine import _read_turn
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from tests.test_request_resolution import setup_case
    r, p, _, q, rows = setup_case()
    r.checkpoint_base[rr.CONTEXT]['image_reference_version'] = 1
    reference = rows[1]['images'][0]['reference']
    p.messages = [{'role':'user','content':[{'type':'image_url','image_url':{'url':'https://media.test/current'},
        '_visual_reference':reference}]}]
    p.stream_kwargs = {}
    q = semantic_request(replace(q,content=[TextPart(text='看看这张和之前哪儿不一样。')]), 'explain')
    rr.freeze(r,q,{'kind':'current','basis':'current_input'})
    seen=[]
    async def stream(**kwargs):
        seen.append(kwargs['messages'])
        yield StreamChunk(content='我来看看。',finish_reason='stop')
    p.adapter.stream_chat = stream
    await _read_turn(p,[],r.cancellation_event,CollectingExecutionSink(),StreamTotals(),[],r,request=q)
    actual=next(m['content'] for m in seen[0] if m['role']=='system' and 'current_visual_input' in str(m['content']))
    assert 'image_ref' in actual and reference['message_id'] not in actual
    assert '历史viewed或文字描述不代表本次还附着那张图' in actual
    assert len(json.loads(actual)['current_visual_input']) == 1
    assert r.pending_image_inputs is None  # Request-scoped visual authority is cleared after delivery.


def test_accepted_flag_without_task_identity_is_not_a_real_image_receipt():
    result = AgentResult('received',metadata={'accepted':True})
    assert result_kind(result) is None
