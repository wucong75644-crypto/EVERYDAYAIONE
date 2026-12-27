"""Strict replies through the sampled host, its projection fence and recovery journal."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from schemas.message import TextPart
from services.adapters.types import StreamChunk
from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
from services.conversation_commands import SafePoint
from services.task_execution import content_delivery as delivery, content_objects as co, request_resolution as rr
from services.task_execution.contracts import TaskError
from tests.test_content_objects import case, run_content_loop
from tests.test_request_resolution import anchored_catalog
from tests.test_structured_skill_reply import block


def author(checkpoint=None):
    r, p, h, q = case(checkpoint)
    anchor = str(r.task_bootstrap.input_message_id)
    q = replace(q, content=[TextPart(text='请写三份出图方案，只写方案。')],
                context_anchor=SimpleNamespace(input_message_id=anchor, base_revision=0))
    q = anchored_catalog(r, q, revision=0)
    frame = ImageRequestContext(image_plan=True, target=rr.Target(kind='current', basis='current_input'),
                                focus='current_request')
    rr.freeze_frame(r, q, frame, 'write', image_count=3)
    p.adapter.provider, p.adapter.model_id = 'dashscope', 'qwen3.8-flash'
    return r, p, h, q


def body(count=3, **extra):
    return json.dumps(dict(shared_blocks=[], items=[dict(blocks=[block(f'正文{i}')]) for i in range(count)],
                           **extra), ensure_ascii=False)


async def no_model(**kwargs):
    pytest.fail('unexpected resampling')
    yield


@pytest.mark.parametrize('kind,code', [
    ('empty', 'empty'), ('whitespace', 'empty'), ('no_chunk', 'interrupted'), ('eof', 'interrupted'),
    ('length', 'length'), ('cut', 'invalid_json'), ('disconnect', 'interrupted'), ('filtered', 'interrupted'),
    ('tool', 'unexpected_calls'), ('builtin', 'unexpected_calls'), ('one', 'count_mismatch'),
    ('mixed', 'invalid_clarification'),
])
async def test_no_action_after_failed_strict_reply(kind, code):
    r, p, h, q = author()
    attempts = []

    async def stream(**kwargs):
        attempts.append(kwargs)
        assert len(attempts) == 1 and not kwargs['tools'] and 'tool_choice' not in kwargs
        if kind == 'no_chunk':
            return
        raw = {'empty': '', 'whitespace': '   ', 'cut': body()[:-2], 'one': body(1),
               'mixed': body(clarification='PRIVATE')}.get(kind, body())
        yield StreamChunk(content=raw)
        if kind == 'disconnect':
            raise ConnectionResetError('PRIVATE')
        if kind == 'tool':
            yield StreamChunk(tool_calls=[{'name': 'generate_image'}])
        if kind == 'builtin':
            yield StreamChunk(builtin_tool_event={'name': 'web_search'})
        if kind != 'eof':
            yield StreamChunk(finish_reason={'filtered': 'content_filter', 'length': 'length'}.get(kind, 'stop'))

    sink, blocks, _ = await run_content_loop(r, p, h, q, stream)
    response = delivery.current(r, q)
    assert response['phase'] == 'rejected' and response['calls'] == []
    failure = response['failure']
    preview = r.checkpoint_base['_content_preview_v1']
    assert failure == preview['failure'] and failure['code'] == code
    assert preview['visible_text'] == sink.text
    assert '尚未保存' in blocks[-1]['text'] and 'PRIVATE' not in str(failure) + blocks[-1]['text']
    if kind == 'one':
        assert failure['missing_items'] == [2, 3]
    assert delivery.pending_response(r, q) is None
    assert not any(message.get('tool_calls') for message in p.messages)
    assert not any(item.get('type') == 'tool_step' for item in blocks)
    _, resumed, _ = await run_content_loop(r, p, h, q, no_model, blocks=list(blocks))
    assert resumed == blocks and not co.catalog(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('clarify', [True, False])
async def test_strict_question_or_verified_original(clarify):
    r, p, h, q = author()

    async def stream(**kwargs):
        assert not kwargs['tools']
        yield StreamChunk(content=body(0, clarification='需要什么背景？') if clarify else body(), finish_reason='stop')

    sink, blocks, totals = await run_content_loop(r, p, h, q, stream)
    h._execute_tool_calls.assert_not_awaited()
    if clarify:
        assert blocks[-1]['text'] == '需要什么背景？' and blocks[-1]['task_status'] == 'waiting_input'
        assert not delivery.current(r, q) and not co.catalog(r.task_execution_state)
    else:
        row, = co.catalog(r.task_execution_state)
        assert len(row['items']) == 3 and delivery.receipt(r, q)['state'] == 'complete'
        assert sink.text == totals.text == blocks[-1]['text'] == '正文0\n\n正文1\n\n正文2'
        assert blocks[-1]['content_artifact_id'] == row['artifact_id']


async def test_explicit_save_rejection_preserves_preview(monkeypatch):
    r, p, h, q = author()

    attempts, saves = [], []

    def reject(*args, **kwargs):
        saves.append(1)
        raise TaskError(co.INVALID_OBJECT)

    monkeypatch.setattr(co, 'save', reject)

    async def stream(**kwargs):
        attempts.append(1)
        yield StreamChunk(content=body(), finish_reason='stop')

    sink, blocks, _ = await run_content_loop(r, p, h, q, stream)
    assert sink.text and delivery.current(r, q)['phase'] == 'rejected'
    assert '未通过' in blocks[-1]['text'] and not co.catalog(r.task_execution_state)
    assert blocks[-1]['task_status'] == 'partial'
    assert 'parameter_repair' not in delivery.current(r, q)
    _, resumed, _ = await run_content_loop(r, p, h, q, stream, blocks=list(blocks))
    assert resumed == blocks and attempts == saves == [1]
    assert not co.objects(r.task_execution_state)
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('status,code', [(401, 'InvalidApiKey'), (402, 'insufficient_quota'),
                                          (429, 'Throttling'), (400, 'DataInspectionFailed')])
async def test_terminal_gateway_error_survives(status, code):
    from services.adapters.dashscope.chat_adapter import DashScopeAPIError
    from services.model_gateway_retry import ModelCallResult, ModelGatewayError
    r, p, h, q = author()
    error = ModelGatewayError(ModelCallResult('id', 'model', 'failed', (), {'prompt_tokens': 20}),
                              DashScopeAPIError('private', status, error_code=code))

    async def stream(**kwargs):
        yield StreamChunk(content=body())
        raise error

    with pytest.raises(ModelGatewayError) as caught:
        await run_content_loop(r, p, h, q, stream)
    assert caught.value is error and not delivery.current(r, q)
    h._execute_tool_calls.assert_not_awaited()


async def test_staged_strict_save_resumes_only_the_original_proposal():
    rollback = True

    async def checkpoint(point, payload):
        if rollback and point == SafePoint.AFTER_TOOL:
            raise RuntimeError('lost ack')
        return {'outcome': 'saved'}

    r, p, h, q = author(checkpoint)

    async def stream(**kwargs):
        yield StreamChunk(content=body(), finish_reason='stop')

    with pytest.raises(RuntimeError, match='lost ack'):
        await run_content_loop(r, p, h, q, stream)
    proposal = delivery.pending_response(r, q)
    assert proposal and not co.catalog(r.task_execution_state)
    preview = r.checkpoint_base['_content_preview_v1']
    source = preview.pop('reply_document')
    assert '尚未确认' in delivery.strict_stop(r, q)
    preview['reply_document'] = source
    rollback = False
    blocks = r.checkpoint_base['content_blocks']
    _, blocks, _ = await run_content_loop(r, p, h, q, no_model, blocks=blocks)
    row, = co.objects(r.task_execution_state)
    assert row.source_call_id == proposal['calls'][0]['id']
    assert delivery.receipt(r, q)['state'] == 'complete'
    assert blocks[-1]['content_artifact_id'] == row.id
    journal = r.checkpoint_base[delivery.KEY]
    journal['artifact_id'] = 'unverified'
    assert '尚未确认' in delivery.strict_stop(r, q)
    r.checkpoint_base[delivery.KEY] = proposal
    assert '尚未确认' in delivery.strict_stop(r, q)
    changed = replace(q, context_anchor=SimpleNamespace(input_message_id='new', base_revision=1))
    assert delivery.pending_response(r, changed) is None
    assert not delivery.strict_stop(r, changed)


@pytest.mark.parametrize('fault', ['foreign', 'owner_missing', 'preview_owner', 'preview_missing',
                                   'input_missing', 'preview_id', 'call_id', 'flags', 'mode', 'round',
                                   'missing_document', 'truncated', 'repair_marker', 'handoff', 'superseded',
                                   'preview_lost', 'journal_lost', 'preview_invalid', 'journal_invalid'])
async def test_unknown_recovery_stops_before_sampling_or_dispatch(fault, monkeypatch):
    from services.handlers.chat import execution_engine as engine
    from services.task_execution.reducer import digest

    async def rollback(point, payload):
        if point == SafePoint.AFTER_TOOL:
            raise RuntimeError('transport lost')
        return {'outcome': 'saved'}

    r, p, h, q = author(rollback)

    async def stream(**kwargs):
        yield StreamChunk(content=body(), finish_reason='stop')

    with pytest.raises(RuntimeError, match='transport lost'):
        await run_content_loop(r, p, h, q, stream)
    value = r.checkpoint_base[delivery.KEY]
    preview = r.checkpoint_base['_content_preview_v1']
    call, = value['calls']
    q = replace(q, replay_context={'next_model_round': value['model_round']})
    if fault == 'foreign':
        value['owner_task_id'] = 'foreign'
    elif fault == 'owner_missing':
        del value['owner_task_id']
    elif fault == 'preview_owner':
        preview['owner'] = 'foreign'
    elif fault == 'preview_missing':
        del preview['owner']
    elif fault == 'input_missing':
        del value['input_revision']
    elif fault == 'preview_id':
        preview['id'] = 'other'
    elif fault == 'call_id':
        call['id'] = 'other'
    elif fault == 'flags':
        call['arguments'] = '{"reply_text":true,"continue_execution":true}'
    elif fault == 'mode':
        preview['image_plan_reply'] = False
    elif fault == 'round':
        value['model_round'] += 1
    elif fault == 'missing_document':
        del preview['reply_document']
    elif fault == 'truncated':
        value['finish_reason'] = 'length'
    elif fault == 'repair_marker':
        value['parameter_repair'] = {'status': 'ready'}
    elif fault == 'superseded':
        value['phase'] = 'superseded'
    elif fault == 'handoff':
        value['handoff_root_task_id'] = 'foreign'
    if fault in ('flags', 'round'):
        call['id'] = engine._stable_actor_tool_call_id(r.turn_id, value['model_round'], 0, co.SAVE, call['arguments'])
    if fault in ('preview_lost', 'journal_lost', 'preview_invalid', 'journal_invalid'):
        key = delivery.KEY if fault.startswith('journal') else '_content_preview_v1'
        if fault.endswith('lost'):
            del r.checkpoint_base[key]
        else:
            r.checkpoint_base[key] = ['PRIVATE']
    value['calls_sha256'] = digest(value['calls'])
    monkeypatch.setattr(engine, '_execute_tools', no_model)
    assert delivery.pending_response(r, q) is None
    sink, blocks, _ = await run_content_loop(r, p, h, q, no_model)
    assert value['phase'] == ('superseded' if fault == 'superseded' else 'proposed')
    assert not co.objects(r.task_execution_state)
    assert not sink.text and [item['text'] for item in blocks] == [delivery.UNCONFIRMED]
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('fault', ['complete', 'legacy', 'new_input', 'superseded', 'other_draft',
                                   'missing_batch', 'missing_call', 'delivery', 'both_calls'])
async def test_committed_strict_save_needs_the_original_artifact(fault):
    from services.task_execution.reducer import digest
    from services.tools.catalog import build_capability_catalog

    r, p, h, q = author()

    async def stream(**kwargs):
        yield StreamChunk(content=body(), finish_reason='stop')

    _, blocks, _ = await run_content_loop(r, p, h, q, stream)
    value = delivery.current(r, q)
    row, = value['saved_batches']
    original, = co.objects(r.task_execution_state)
    assert row['source_call_id'] == original.source_call_id
    if fault == 'new_input':
        changed = replace(q, context_anchor=SimpleNamespace(input_message_id='next', base_revision=1))
        assert not delivery.strict_stop(r, changed) and not delivery.current(r, changed)
        return
    if fault == 'legacy':
        for key in ('reply_protocol', 'document_sha256', 'saved_batches'):
            del value[key]
    if fault in ('complete', 'legacy'):
        resumed = replace(q, replay_context={'next_model_round': value['model_round'] + 1})
        assert not delivery.strict_stop(r, resumed)
        _, restored, _ = await run_content_loop(r, p, h, resumed, no_model, blocks=list(blocks))
        assert restored == blocks and co.objects(r.task_execution_state) == [original]
        return
    if fault == 'superseded':
        value['phase'] = 'superseded'
    elif fault == 'other_draft':
        # Simulate two independently registered drafts under the same owner.
        r.task_execution_state = r.task_execution_state.model_copy(update={'status': 'active'})
        call = dict(id='another', name=co.SAVE, arguments=json.dumps({'text': '另一份稿件'}))
        r.task_execution_state, other, _, _ = co.save(r, call, build_capability_catalog())
        value['artifact_id'] = other.id
        row.update(artifact_id=other.id, sha256=other.sha256)
    elif fault == 'missing_batch':
        del value['saved_batches']
    elif fault == 'missing_call':
        del row['source_call_id']
    elif fault == 'delivery':
        row['content_delivery_id'] = 'another'
    elif fault == 'both_calls':
        value['calls'][0]['id'] = row['source_call_id'] = 'another'
        value['calls_sha256'] = digest(value['calls'])
    assert delivery.strict_stop(r, q) == delivery.UNCONFIRMED
    before = co.objects(r.task_execution_state)
    _, restored, _ = await run_content_loop(r, p, h, q, no_model, blocks=list(blocks))
    assert restored[-1]['text'] == delivery.UNCONFIRMED and co.objects(r.task_execution_state) == before
