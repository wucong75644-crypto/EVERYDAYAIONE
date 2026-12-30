"""The production failure starts before target selection, not with frozen write."""
import json
from dataclasses import replace
import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.agent.image.ecommerce_planner.workflow import WorkflowBinding
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.task_execution import request_resolution as rr, content_objects as co
from tests.test_prompt_items_delivery import prompt_case
from tests.test_skill_image_routing import flow
from tests.test_content_objects import run_content_loop


async def unresolved_case():
    r, p, h, q = await prompt_case(ordinary_reply=True)
    r.skill_coordination = True
    from tests.test_request_resolution import anchored_catalog
    q = anchored_catalog(r, q)
    rr.context(r)['requests'][0].update(turn_number=1, text_excerpt='写一个提示词')
    w = flow()
    w.request, w.runtime, w.handler = q, r, h
    w.route = {'kind': 'ordinary_image', 'mode': 'new'}
    w.value = WorkflowBinding(kind='ordinary_image', root_task_id=r.task_id, window_task_id=r.task_id, generation_run_id=r.task_id)
    w._coordinated = False
    p.ecom_workflow = w
    return r, p, h, q


@pytest.mark.parametrize('replay', [False, True])
@pytest.mark.parametrize('ordinary', [False, True])
async def test_unresolved_skill_can_author_without_forced_target_then_saves_once(replay, ordinary):
    r, p, h, q = await unresolved_case()
    if replay:
        q = replace(q, replay_context={**r.checkpoint_base, 'skill_runtime': r.skill_runtime.checkpoint()})
        p.ecom_workflow.request = q
    from services.task_execution.request_window import chat_input
    if ordinary:
        r.chat_input_facts = chat_input(r, q, p.execution_context)
        assert r.chat_input_facts
    else:
        from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
        frame = ImageRequestContext(target={'kind': 'current', 'basis': 'current_input'},
            focus='current_request', reference_usage='input')
        rr.freeze_frame(r, q, frame, 'write', image_count=1)
    p.adapter.provider = 'dashscope'
    p.adapter.model_id = 'qwen3.8-flash'
    calls = 0
    async def model(**kwargs):
        nonlocal calls
        calls += 1
        assert calls == 1 and '本轮动作与目标尚未解析' not in str(kwargs['messages'])
        if ordinary:
            # A prior write projection cannot force the author's output format.
            assert co.SAVE in {tool['function']['name'] for tool in kwargs['tools']}
            args = {'document': {'items': [{'blocks': [{'text': '完整提示词原文。'}]}]}}
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='draft', name=co.SAVE,
                arguments_delta=json.dumps(args))], finish_reason='tool_calls')
            return
        assert kwargs['response_format']['type'] == 'json_schema'
        yield StreamChunk(content=json.dumps({'shared_blocks': [], 'items': [{'blocks': [{'markdown': '完整提示词原文。',
            'purpose': 'input'}]}]}, ensure_ascii=False))
        yield StreamChunk(finish_reason='stop')
    sink = CollectingExecutionSink()
    _, blocks, totals = await run_content_loop(r, p, h, q, model, sink=sink)
    assert calls == 1 and len(co.catalog(r.task_execution_state)) == 1, (blocks, r.checkpoint_base.get('_content_response_v1'), r.checkpoint_base.get('_content_preview_v1'))
    assert [b['text'] for b in blocks if b['type'] == 'text'] == ['完整提示词原文。']
    assert sink.text == totals.text == '完整提示词原文。'
    assert not r.task_execution_state.operations
    h._execute_tool_calls.assert_not_awaited()

@pytest.mark.parametrize('with_material', [False, True])
async def test_rejected_visible_proposal_resumes_after_selection_without_reauthoring(with_material):
    from services.handlers.chat.content_stream import PromptPreview
    from services.task_execution.content_delivery import stage_response, pending_response, current
    from services.handlers.chat.execution_engine import _build_replay_context
    from tests.test_model_directed_loop import execute
    from tests.model_update_fixtures import call
    r, p, h, q = await unresolved_case()
    p.content_controls_available = True
    p.content_preview_available = True
    p.content_visible_tools = {co.SAVE: co.save_schema(r)['function']}
    text = '原始提示词，中文与空格  不可重写。'
    args = {'document': {'items': [{'blocks': [{'text': text}]}]}, 'delivery_complete': True}
    if with_material:
        source = str(r.task_bootstrap.input_message_id)
        context = r.checkpoint_base[rr.CONTEXT]
        context['image_reference_version'] = 1
        context['requests'][0]['images'] = [{'reference': {'message_id': source, 'content_index': 1}, 'name': '原图.png'}]
        args['document']['items'][0]['materials'] = [{'reference': {'message_id': source, 'content_index': 1},
            'role': '原图', 'usage': 'input'}]
        from services.task_execution.image_reference_catalog import for_runtime
        args = for_runtime(r).encode(args)
        assert 'image_ref' in args['document']['items'][0]['materials'][0]['reference']
    original = call(co.SAVE, args, 'original-save')
    blocks = []
    sink = CollectingExecutionSink()
    preview = PromptPreview(r)
    await preview.update({0: original}, blocks, sink, force=True)
    key = blocks[0]['content_delivery_id']
    await stage_response(r, q, p, blocks, 0, 0, '', [original], 'tool_calls', _build_replay_context)
    await execute(r, p, h, q, [original], blocks)
    assert current(r, q)['phase'] == 'proposed' and current(r, q)['control_pending'], (current(r,q), p.messages[-1])
    assert pending_response(r, q) is None and not co.catalog(r.task_execution_state)
    sampled = 0
    async def model(**kwargs):
        nonlocal sampled
        sampled += 1
        assert sampled == 1, 'The retained body must resume without another model generation'
        assert co.SAVE in {t['function']['name'] for t in kwargs['tools']}
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='resolve', name='resolve_request_target',
            arguments_delta=json.dumps({'intent': 'write', 'request_context': {
                'focus': 'current_request', 'target': {'kind': 'current', 'basis': 'current_input'}}}))])
        yield StreamChunk(finish_reason='tool_calls')
    _, blocks, _ = await run_content_loop(r, p, h, q, model, blocks=blocks, sink=sink)
    final, = [b for b in blocks if b['type'] == 'text']
    assert final['text'] == text and final['content_delivery_id'] == key
    assert final['content_artifact_id'] and not final['content_incomplete']
    assert len(co.catalog(r.task_execution_state)) == 1 and sampled == 1
    ids = [c['id'] for m in p.messages for c in m.get('tool_calls', [])]
    assert len(ids) == len(set(ids)), 'Retries must not duplicate provider tool-call IDs'
    h._execute_tool_calls.assert_not_awaited()
