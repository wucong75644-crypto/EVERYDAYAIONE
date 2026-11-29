"""Incident regressions: real projections, frozen catalogs and bounded recovery."""
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from services.adapters.types import StreamChunk
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.handlers.chat_context.history_loader import _row_to_oai_messages
from services.handlers.chat_context.history_outcomes import HISTORY_FACTS, model_history
from services.task_execution import request_resolution as rr
from services.task_execution.reference_boundary import ModelReferenceBoundary


def test_history_prose_facts_budget_and_provider_boundaries_agree():
    from services.handlers.context_compressor.budget import enforce_budget
    from services.handlers.context_compressor.tokens import estimate_tokens
    from services.adapters.dashscope.responses import response_input
    from services.adapters.openrouter.chat_adapter import OpenRouterChatAdapter
    row = {'id': str(uuid4()), 'role': 'assistant', 'context_revision': 5,
        'content': [{'type': 'text', 'text': '这是按第三个方案做的。' * 200},
            {'type': 'tool_step', 'tool_name': 'generate_image', 'tool_call_id': 'private-call', 'status': 'completed'}]}
    messages, _ = _row_to_oai_messages(row, 0)
    assert messages[0]['content'] == row['content'][0]['text']
    assert 'private-call' not in messages[0]['content']
    assert estimate_tokens(messages) > estimate_tokens([{k:v for k,v in messages[0].items() if k != HISTORY_FACTS}])
    messages.append({'role': 'user', 'content': '最早那张再发我看看。'})
    enforce_budget(messages, 200)
    assert messages[0]['content'] == '[已归档]'
    assert messages[0][HISTORY_FACTS]['outcomes'][0]['facts']['call_id'] == 'private-call'
    projected, _ = ModelReferenceBoundary(None).model_input(messages, [])
    assert model_history(projected) == projected
    assert all(HISTORY_FACTS not in m for m in projected)
    assert any(m['role'] == 'system' and 'private-call' in m['content'] for m in projected)
    assert all('private-call' not in str(m.get('content')) for m in projected if m['role'] == 'assistant')
    assert any('private-call' in json.dumps(m) for m in response_input(messages, 'qwen3.8-flash'))
    assert all(HISTORY_FACTS not in m for m in OpenRouterChatAdapter._chat_messages(messages))


def test_continuation_adds_new_results_without_rebinding_old_handles_or_view_proof():
    from tests.test_image_reference_catalog import snapshot
    from services.task_execution.image_history import register_completed_images, scope, mark_viewed, was_viewed
    from services.task_execution.image_reference_catalog import for_runtime
    from services.task_execution.image_visual_input import prepare, commit
    from services.handlers.chat.content_tools import READ_SCHEMA
    cp = {'_request_context_v1': snapshot()}
    r = SimpleNamespace(task_id=str(uuid4()), checkpoint_base=cp)
    old_catalog = for_runtime(r)
    original = next(iter(old_catalog.references.values()))
    mark_viewed(r, original)
    old_scope = scope(r)
    mid = str(uuid4()); tid = str(uuid4())
    image = {'message_id': mid, 'content_index': 1, 'task_id': tid, 'sha256': 'a'*64}
    child = {'child_task_id': tid, 'part': {'type': 'image', 'name': '新版灯塔.png'}, 'message_revision': 9}
    frozen = copy.deepcopy(cp['_request_context_v1'])
    for _ in range(2):
        register_completed_images(cp, [image], [child], event_id='completed-event')
    new_catalog = for_runtime(r)
    assert cp['_request_context_v1'] == frozen and scope(r) == old_scope
    assert all(new_catalog.references[key] == ref for key, ref in old_catalog.references.items())
    assert was_viewed(r, original)
    new_ref = {'message_id': mid, 'content_index': 1}
    handle = new_catalog.reverse[new_catalog.identity(new_ref)]
    assert new_catalog.decode({'image_ref': handle}) == new_ref
    r.task_image_completion = SimpleNamespace(event_id='completed-event')
    current = next(c for c in for_runtime(r).candidates if c['image_ref'] == handle)
    assert current['current_completion_result'] and not current['retrieved_from_history']
    r.task_image_completion = None
    assert not was_viewed(r, new_ref)
    assert len(cp['_historical_image_catalog_v1']['images']) == 1
    assert cp['_historical_image_catalog_v1']['images'][0]['source_turn'] == 2
    event = {'published_images': [image]}
    projected = new_catalog.encode(event)
    assert projected['published_images'][0]['image_ref'] == handle
    assert 'message_id' not in projected['published_images'][0]
    tools = new_catalog.tools([READ_SCHEMA])
    Draft202012Validator(tools[0]['function']['parameters']).validate({'view_image': {'image_ref': handle}})
    token = prepare(r, [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'https://test.invalid/new'}}],
        '_visual_input_sources': [{'url': 'https://test.invalid/new', 'reference': new_ref}]}])
    assert new_ref in token['references']
    assert not was_viewed(r, new_ref)
    commit(r, token)
    assert was_viewed(r, new_ref)
    with pytest.raises(ValueError, match='IDENTITY_CHANGED'):
        register_completed_images(cp, [{**image, 'sha256': 'b'*64}], [child], event_id='completed-event')


@pytest.mark.asyncio
async def test_router_failure_cannot_stream_or_finish_with_a_display_claim(monkeypatch):
    from tests.test_existing_image_delivery import scenario
    from services.handlers.chat.execution_engine import _run_loop
    r, p, h, q, _, _ = scenario(monkeypatch)
    bound = rr.binding(r)
    bound.update(status='ambiguous', target={'kind': 'ambiguous', 'basis': 'ambiguous'},
        rejection={'code': 'IMAGE_WORKFLOW_UNAVAILABLE'}, action={'intent': None, 'request_context': {}})
    p.stream_kwargs = {}
    replies = []
    async def stream(**kwargs):
        replies.append(kwargs)
        yield StreamChunk(content='已经把最早的图发给你了。', finish_reason='stop')
    p.adapter.stream_chat = stream
    sink = CollectingExecutionSink(); blocks = []
    await _run_loop(handler=h, request=q, prepared=p, runtime=r, cancellation_event=r.cancellation_event,
        sink=sink, totals=StreamTotals(), blocks=blocks)
    assert 1 < len(replies) <= 3
    assert '已经把最早的图发给你了' not in sink.text
    assert any('未能完成动作和目标核实' in b.get('text', '') for b in blocks)
    assert not any(b.get('type') == 'image' for b in blocks)
    assert any('REQUEST_ACTION_UNRESOLVED' in str(m.get('content')) for m in replies[0]['messages'])
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_unresolved_explanation_is_bounded_but_clarification_is_allowed(monkeypatch):
    from tests.test_existing_image_delivery import scenario
    from services.task_execution.text_delivery import check
    r, _, _, q, _, _ = scenario(monkeypatch)
    rr.binding(r).update(status='ambiguous', rejection={'code': 'IMAGE_WORKFLOW_ARGUMENTS_INVALID'})
    assert check(r, q, {'purpose': 'clarification'}) is None
    assert check(r, q, {'purpose': 'explanation'})['stopped'] is False
    assert check(r, q, {'purpose': 'explanation'})['stopped'] is True


@pytest.mark.parametrize('change', ['none', 'continue', 'invalid_scope', 'stale', 'missing_receipt', 'unknown_receipt', 'pending_batch', 'draft', 'waiting', 'new_change'])
def test_status_only_sampling_is_skipped_only_for_proven_image_scope(monkeypatch, change):
    from tests.test_image_completion_policy import completed_case
    from services.task_execution.image_completion_policy import can_wait_for_images
    from schemas.message import TextPart
    source, _, cp, task, _, _ = completed_case()
    owner = cp['_request_resolution_v1']['execution_task_id']
    r = SimpleNamespace(task_id=owner, checkpoint_base=cp,
        task_execution_state=source.model_copy(update={'status': 'active'}))
    q = SimpleNamespace(content=[TextPart(text='第三个做成图，正方形，一千就行。')],
        context_anchor=SimpleNamespace(input_message_id=task['input_message_id'], base_revision=8))
    monkeypatch.setattr('services.task_execution.content_completion.phase', lambda *a: None)
    ops = list(source.operations)
    monkeypatch.setattr(rr, 'current_image_effects', lambda *a: (ops, False))
    frame = cp['_request_resolution_v1']['action']['request_context']
    if change == 'continue': frame['image_completion_scope']['after_images'] = 'continue'
    elif change == 'invalid_scope': frame['image_completion_scope']['extra'] = 'old snapshot field'
    elif change == 'stale': q.context_anchor.base_revision += 1
    elif change == 'missing_receipt': ops.clear()
    elif change == 'unknown_receipt': r.task_execution_state = source.model_copy(update={'status': 'active',
        'operations': (source.operations[0].model_copy(update={'status': 'uncertain'}),)})
    elif change == 'pending_batch': cp['messages'].append({'role':'assistant','tool_calls':[{'id':'pending','function':{'name':'code_execute','arguments':'{}'}}]})
    elif change == 'draft': cp['_content_response_v1'] = {'phase': 'staged'}
    elif change == 'waiting': frame['media'] = {'wait_for': [3]}
    elif change == 'new_change': r.task_user_changes = SimpleNamespace(items=[SimpleNamespace(owner_task_id=owner,
        event_id='event', message_sha256='hash', delivered=False)])
    assert can_wait_for_images(r, q) is (change == 'none')


def test_history_source_facts_do_not_split_a_resumed_tool_protocol():
    messages = [{'role':'assistant','tool_calls':[{'id':'read','function':{'name':'read_conversation_text','arguments':'{}'}}],
        HISTORY_FACTS:{'source_message_id':'interrupted-source'}},
        {'role':'tool','tool_call_id':'read','content':'original result'}]
    projected=model_history(messages)
    call_index=next(i for i,m in enumerate(projected) if m.get('tool_calls'))
    assert projected[call_index+1]['tool_call_id']=='read'
    assert projected[call_index-1]['role']=='system'


@pytest.mark.asyncio
@pytest.mark.parametrize('intent', ['edit', 'generate', 'write_then_submit_images', 'explain'])
async def test_view_required_preserves_every_valid_image_action_and_its_constraints(monkeypatch, intent):
    from services.agent.image.ecommerce_planner.workflow import EcommerceWorkflow
    from services.task_execution.image_history import mark_viewed
    from tests.test_existing_image_delivery import scenario
    r, p, h, q, ref, _ = scenario(monkeypatch)
    rr.context(r)['image_provenance_version'] = 1
    from schemas.message import TextPart
    q = replace(q, params={}, content=[TextPart(text='把这张图改一下，做好后比较一下')])
    workflow = EcommerceWorkflow.__new__(EcommerceWorkflow)
    workflow.runtime, workflow.request, workflow.handler, workflow.prepared = r, q, h, p
    workflow.previous, workflow.value, workflow.allow_server_planning = None, None, False
    target = {'kind': 'image', 'basis': 'explicit_reference', 'source_message_id': ref['message_id'], 'content_index': ref['content_index']}
    workflow.route = {'kind':'ordinary_image','mode':'new','reuse_through_stage':0,'intent':intent,
        'request_context': {'focus':'selected_target','target': target,
            'size': {'aspect_ratio':'1:1','resolution':'2K'},
            'image_action': 'display_existing' if intent == 'explain' else None,
            'image_completion_scope': {'after_images':'continue','evidence':['做好后比较一下']}}}
    p.ecom_workflow = workflow
    await workflow.identify()
    rejected = rr.binding(r)
    assert rejected['rejection']['candidate_target']['source_message_id'] == ref['message_id']
    assert rejected['rejection']['requested_intent'] == workflow.value.intent == intent
    assert workflow.value.request_context.size.resolution == '2K'
    assert rr.routing_incomplete(r, q)
    mark_viewed(r, ref)
    await rr.select(r, q, p, {'intent':intent,'request_context': {'focus':'selected_target','target':target,
        'image_action': 'display_existing' if intent == 'explain' else None}})
    assert rr.binding(r)['status'] == 'resolved'
    assert workflow.value.request_context.size.resolution == '2K'
    assert workflow.value.request_context.image_completion_scope.after_images == 'continue'


def test_redisplayed_image_keeps_verified_file_metadata_and_original_identity(monkeypatch):
    from services.handlers.chat import content_tools
    from services.handlers.chat_context.image_sources import image_sources
    from schemas.media_parts import ImagePart
    original = {'message_id': str(uuid4()), 'content_index': 0}
    native = {'workspace_path': '下载/AI图片/灯塔.png', 'name': '灯塔.png', 'width': 1024, 'height': 1024}
    monkeypatch.setattr(content_tools, '_resolve_image_view', lambda *a: (original, native, 'https://test.invalid/lighthouse.png'))
    block = content_tools.show_image(None, None, None, original)
    persisted = ImagePart.model_validate(block).model_dump(mode='json', exclude_none=True)
    row = {'id':str(uuid4()),'role':'assistant','content':[persisted]}
    source, = image_sources(row)
    assert source['available'] and source['original_reference'] == original
    assert source['provenance'] == 'displayed_existing'
    assert persisted['workspace_path'] == native['workspace_path']
    assert (persisted['width'], persisted['height']) == (1024, 1024)
    messages, _ = _row_to_oai_messages(row, 0)
    facts = messages[0][HISTORY_FACTS]['outcomes'][0]['facts']
    assert facts['source_message_id'] == original['message_id']
    assert facts['source_content_index'] == 0


@pytest.mark.asyncio
async def test_loop_summary_keeps_structured_delivery_facts_without_orphan_calls(monkeypatch):
    from services.handlers.context_compressor.summary import compact_loop_with_summary
    from tests.test_context_compressor import _make_tool_loop_messages
    messages = _make_tool_loop_messages(5)
    first = next(m for m in messages if m.get('tool_calls'))
    first[HISTORY_FACTS] = {'source_message_id': 'old-published-result', 'outcomes': [{'kind':'image','status':'published'}]}
    monkeypatch.setattr('services.context_summarizer._call_summary_model', AsyncMock(return_value='旧任务已经执行。'))
    assert await compact_loop_with_summary(messages, max_tokens=10, trigger_ratio=0.01)
    retained = next(m for m in messages if m.get(HISTORY_FACTS))
    assert retained['content'] == '[已归档]' and not retained.get('tool_calls')
    projected = model_history(messages)
    assert any(m['role']=='system' and 'old-published-result' in m.get('content','') for m in projected)
