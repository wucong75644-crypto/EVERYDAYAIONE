"""Delivery closure through the existing disposable, socket-only SQL fixture."""
import copy
from dataclasses import replace
from uuid import UUID

import pytest
from services.task_execution import content_delivery as delivery, content_objects as co
from services.task_execution.contracts import TaskState
from services.task_execution.pending_batch import recover_pending_batch
from services.handlers.chat.execution_engine import _execute_tools, _RepeatedToolCallGuard
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.conversation_commands import SafePoint
from tests.test_model_directed_loop import case, execute
from tests.model_update_fixtures import call
from tests.test_delivery_finish import finish_call
from tests.test_skill_composition_postgres import seed, connect
from tests.test_task_execution_postgres import save
from tests.test_content_objects_postgres import content_db
from tests.test_model_directed_dispatch_postgres import dispatch_db, controls_db
from tests.test_task_execution_followup_reuse_postgres import (
    followup_db, continuation_db, native_result_db, children_db, operation_db,
    task_db, composition_db, ecom_db, isolated_db,
)


async def seeded(db, *, fail_close=False, request_context=False):
    f = seed(db)
    switches = {'fail_close': fail_close, 'lose_close_reply': False, 'fail_question': False, 'lose_question_reply': False}
    async def checkpoint(point, payload):
        question = point == SafePoint.AFTER_TOOL and payload.get('_request_response_v1', {}).get('projected')
        if question and switches['fail_question']:
            raise RuntimeError('injected before SQL question')
        with connect(f) as connection:
            if switches['fail_close'] and point == SafePoint.AFTER_TOOL and payload.get(delivery.KEY, {}).get('closure'):
                raise RuntimeError('injected before SQL close')
            result = save(connection, f, payload, expected=payload.get('_task_execution_expected_revision', 0))
        if (switches['lose_close_reply'] and point == SafePoint.AFTER_TOOL
                and payload.get(delivery.KEY, {}).get('closure', {}).get('phase') == 'committed'):
            raise RuntimeError('injected lost reply after SQL commit')
        if question and switches['lose_question_reply']:
            raise RuntimeError('injected lost question reply')
        return result
    r, p, h, q = case(checkpoint)
    r.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(f['task']), conversation_id=UUID(f['conv']),
        actor_user_id=UUID(f['user']), input_message_id=UUID(f['message']),
        execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id': f['user']}))
    r.task_id, r.conversation_id, r.turn_id = f['task'], f['conv'], f['turn']
    p.execution_context = replace(p.execution_context, actor_user_id=f['user'], workspace_owner_id=f['user'],
        conversation_id=f['conv'], task_id=f['task'])
    q = replace(q, user_id=f['user'], conversation_id=f['conv'], task_id=f['task'])
    p.content_controls_available = True
    if request_context:
        from services.task_execution import request_resolution as rr
        r.checkpoint_base[rr.CONTEXT] = {'input_message_id': f['message'], 'requests': [], 'catalog_version': 1}
        from tests.semantic_fixtures import semantic_request
        target = {'kind': 'current', 'basis': 'current_input'}
        q = semantic_request(q, 'write', target=target)
        rr.freeze(r, q, target)
    blocks = await execute(r, p, h, q, [call(co.SAVE, {'text': '# 实际稿件\n\n保留产品结构。',
        'delivery_complete': False}, 'sql-save')])
    return f, switches, r, p, h, q, blocks


def loaded(f):
    with connect(f) as connection:
        cp = connection.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (f['task'],)).fetchone()[0]
        logical = connection.execute('SELECT state FROM agent_task_states WHERE root_task_id=%s', (f['task'],)).fetchone()[0]
    assert cp['_task_execution'] == logical
    return cp


@pytest.mark.asyncio
async def test_save_and_close_use_same_original_sql_without_new_artifact(content_db):
    f, _, r, p, h, q, blocks = await seeded(content_db)
    before = loaded(f)
    c = finish_call(r, q)
    await execute(r, p, h, q, [c], blocks)
    closed = loaded(f)
    assert closed[delivery.KEY]['closure']['phase'] == 'committed'
    assert closed[delivery.KEY]['delivery_complete'] is True
    assert closed['_task_execution']['artifacts'] == before['_task_execution']['artifacts']
    assert closed['messages'][-2]['tool_calls'][0]['id'] == closed['messages'][-1]['tool_call_id']
    assert len(closed['content_blocks']) == 1 and closed['content_blocks'][0]['content_delivery_final']


@pytest.mark.asyncio
async def test_restart_loads_sql_proposal_then_original_pending_batch_can_close(content_db):
    f, switches, r, p, h, q, blocks = await seeded(content_db, fail_close=True)
    c = finish_call(r, q)
    with pytest.raises(RuntimeError, match='injected'):
        await execute(r, p, h, q, [c], blocks)
    checkpoint = loaded(f)
    assert checkpoint[delivery.KEY]['closure']['phase'] == 'proposed'
    assert checkpoint[delivery.KEY]['delivery_complete'] is False
    r.checkpoint_base = copy.deepcopy(checkpoint)
    r.task_execution_state = TaskState.model_validate(checkpoint['_task_execution'])
    p.messages[:] = checkpoint['messages']
    blocks[:] = checkpoint['content_blocks']
    switches['fail_close'] = False
    await recover_pending_batch(prepared=p, runtime=r, request=q, handler=h,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=blocks,
        cancellation_event=r.cancellation_event, model_round=1,
        execute_tools=_execute_tools, repeated_tool_call_guard=_RepeatedToolCallGuard())
    closed = loaded(f)
    assert closed[delivery.KEY]['closure']['phase'] == 'committed'
    assert closed[delivery.KEY]['delivery_complete'] is True
    assert len(co.objects(r.task_execution_state)) == 1


@pytest.mark.asyncio
async def test_lost_commit_reply_restores_real_closed_result_without_sampling(content_db):
    from tests.test_content_objects import run_content_loop
    f, switches, r, p, h, q, blocks = await seeded(content_db)
    switches['lose_close_reply'] = True
    with pytest.raises(RuntimeError, match='after SQL commit'):
        await execute(r, p, h, q, [finish_call(r, q)], blocks)
    checkpoint = loaded(f)
    assert checkpoint[delivery.KEY]['closure']['phase'] == 'committed'
    r.checkpoint_base = copy.deepcopy(checkpoint)
    r.task_execution_state = TaskState.model_validate(checkpoint['_task_execution'])
    p.messages[:] = checkpoint['messages']
    blocks[:] = checkpoint['content_blocks']
    switches['lose_close_reply'] = False
    async def no_model(**kwargs):
        pytest.fail('A committed close must not sample another model or save another draft')
        yield
    await run_content_loop(r, p, h, q, no_model, blocks=blocks)
    assert r.task_execution_state.status == 'completed'
    assert len(co.objects(r.task_execution_state)) == 1
    assert loaded(f)[delivery.KEY]['delivery_complete'] is True


@pytest.mark.asyncio
async def test_exhausted_close_repairs_commit_partial_without_losing_saved_text(content_db):
    import json
    f, _, r, p, h, q, blocks = await seeded(content_db)
    for index in range(3):
        c = finish_call(r, q, key=f'invalid-{index}')
        args = json.loads(c['arguments'])
        args['text'] = '收尾不允许新正文'
        c['arguments'] = json.dumps(args, ensure_ascii=False)
        await execute(r, p, h, q, [c], blocks)
    checkpoint = loaded(f)
    assert checkpoint['_task_execution']['status'] == 'partial'
    assert checkpoint[delivery.KEY]['delivery_complete'] is False
    assert len(co.objects(r.task_execution_state)) == 1
    assert checkpoint['content_blocks'][-1]['content_incomplete']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'fail_question', 'lose_question_reply'])
async def test_clarification_sql_state_and_display_are_one_commit(content_db, failure):
    from services.task_execution import request_resolution as rr
    from tests.test_content_objects import run_content_loop
    f, switches, r, p, h, q, blocks = await seeded(content_db, request_context=True)
    before = loaded(f)
    if failure:
        switches[failure] = True
    question = call(rr.RESPOND, {'purpose': 'clarification', 'text': '需要哪种光效？'}, 'sql-question')
    if failure:
        with pytest.raises(RuntimeError, match='injected'):
            await execute(r, p, h, q, [question], blocks)
    else:
        await execute(r, p, h, q, [question], blocks)
    checkpoint = loaded(f)
    assert checkpoint['_task_execution']['artifacts'] == before['_task_execution']['artifacts']
    assert checkpoint[delivery.KEY]['delivery_complete'] is False
    if failure == 'fail_question':
        assert checkpoint['_task_execution']['status'] == 'active'
        assert not any(b.get('request_response_final') for b in checkpoint['content_blocks'])
        return
    assert checkpoint['_task_execution']['status'] == 'waiting_input'
    assert checkpoint['messages'][-2]['tool_calls'][0]['id'] == checkpoint['messages'][-1]['tool_call_id']
    assert sum(b.get('request_response_final', False) for b in checkpoint['content_blocks']) == 1
    r.checkpoint_base = copy.deepcopy(checkpoint)
    r.task_execution_state = TaskState.model_validate(checkpoint['_task_execution'])
    p.messages[:] = checkpoint['messages']
    blocks[:] = checkpoint['content_blocks']
    switches['lose_question_reply'] = False
    async def no_model(**kwargs):
        pytest.fail('Persisted clarification must not be sampled or displayed twice')
        yield
    await run_content_loop(r, p, h, q, no_model, blocks=blocks)
    assert sum(b.get('request_response_final', False) for b in blocks) == 1
