"""Common authoring source survives the original fenced SQL checkpoint path."""
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID
import copy
import json

import pytest
from psycopg.types.json import Jsonb

from services.conversation_commands import SafePoint
from services.task_execution import content_objects as co, request_resolution as rr
from services.task_execution.contracts import TaskState
from tests.test_common_reply_channel import source_case
from tests.test_content_objects import ref, run_content_loop
from tests.test_skill_composition_postgres import seed, connect
from tests.test_task_execution_postgres import save
from tests.test_delivery_finish_postgres import (
    loaded, content_db, dispatch_db, controls_db, followup_db, continuation_db,
    native_result_db, children_db, operation_db, task_db, composition_db, ecom_db, isolated_db,
)
from services.adapters.types import StreamChunk, ToolCallDelta
from services.handlers.chat.execution_sink import CollectingExecutionSink


@pytest.mark.parametrize('heading', ['方案', '### 封面方向'])
@pytest.mark.parametrize('finish', ['stop', 'length'])
async def test_complete_unindexed_message_is_recovered_by_existing_range_json(content_db, heading, finish):
    import hashlib
    import psycopg
    from core.local_db import LocalDBClient
    from core.db_scope import ScopedDatabaseClient, DatabaseScope, DatabaseAccessKind
    from services.handlers.chat import content_tools
    from services.handlers.chat.outcome_builder import build_content_parts
    from tests.test_model_directed_loop import case, execute
    from tests.test_task_execution_model_bridge import call
    from tests.test_task_execution_followup_reuse_postgres import new_turn
    from tests.semantic_fixtures import semantic_request
    from schemas.message import TextPart

    r, p, h, q, _, _ = await source_case('plain')
    labels = ('1', '2') if heading == '方案' else ('甲', '乙')
    text = f'{heading}{labels[0]}\n晨光文具海报。\n\n{heading}{labels[1]}\n夜景文具广告。'

    async def model(**kwargs):
        yield StreamChunk(content=text)
        yield StreamChunk(finish_reason=finish)

    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    parts = [part.model_dump(mode='json', exclude_none=True)
             for part in build_content_parts(blocks, fallback_text=totals.text)]
    assert parts[0]['text'] == text and not co.catalog(r.task_execution_state)
    assert parts[0]['content_incomplete'] is (finish != 'stop')
    first = seed(content_db)
    with psycopg.connect(content_db) as c:
        c.execute("UPDATE messages SET status='completed',context_revision=0,content=%s WHERE id=%s",
                  (Jsonb([{'type': 'text', 'text': '写两个文字方案。'}]), first['message']))
    _, second, message_id, _, _ = new_turn(content_db, old=first,
        text='按第一个方案生成图片。', reply=parts)
    client = LocalDBClient(psycopg.conninfo.make_conninfo(content_db, user='everydayai'), min_size=1, max_size=2)
    db = ScopedDatabaseClient(client, DatabaseScope(second['user'], None, DatabaseAccessKind.RUNTIME))
    try:
        async def checkpoint(point, payload):
            with connect(second) as c:
                if '_task_execution' in payload:
                    return save(c, second, payload, expected=payload.get('_task_execution_expected_revision', 0))
                return c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                    (second['task'], second['token'], point.value, Jsonb(payload))).fetchone()[0]

        current, prepared, handler, request = case(checkpoint)
        current.task_id, current.turn_id, current.conversation_id = second['task'], second['turn'], second['conv']
        current.task_bootstrap = replace(current.task_bootstrap, task_id=UUID(second['task']),
            conversation_id=UUID(second['conv']), actor_user_id=UUID(second['user']),
            input_message_id=UUID(second['message']), original_goal='按第一个方案生成图片。',
            execution_identity=current.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id': second['user']}))
        prepared.execution_context = replace(prepared.execution_context, actor_user_id=second['user'],
            workspace_owner_id=second['user'], task_id=second['task'], conversation_id=second['conv'])
        prepared.content_controls_available = True
        request = semantic_request(replace(request, task_id=second['task'], conversation_id=second['conv'],
            user_id=second['user'], content=[TextPart(text='按第一个方案生成图片。')],
            context_anchor=SimpleNamespace(input_message_id=second['message'], base_revision=2)), 'generate')
        handler.db = db
        await execute(current, prepared, handler, request, [call('read_conversation_text', {'message_id': message_id}, 'read-original')])
        read = json.loads(prepared.messages[-1]['content'])
        assert read['ok'] and read['messages'][0]['text'] == text
        execution_read = content_tools.source_text(db, second['task'], prepared.execution_context,
            {'message_id': message_id, '_full': True, '_for_execution': True})
        if finish != 'stop':
            assert execution_read['messages'] == []
            return
        assert execution_read['messages'][0]['text'] == text
        source = {'message_id': message_id, 'content_index': 0, 'items': [
            {'title': '方案1', 'first_line': 1, 'last_line': 2},
            {'title': '方案2', 'first_line': 4, 'last_line': 5},
        ]}
        await execute(current, prepared, handler, request, [call(co.SAVE,
            {'message_source': source, 'continue_execution': True}, 'recover-original')])
        result = json.loads(prepared.messages[-1]['content'])
        assert result['ok'], result
        row, = co.catalog(current.task_execution_state)
        _, document, _ = co.load(current.task_execution_state, ref(row))
        assert json.loads(document.notes)['message_source']['sha256'] == hashlib.sha256(text.encode()).hexdigest()
        native, _ = co.compile_input(current.task_execution_state, 'generate_image', {}, ref(row))
        assert native['prompt'] == ''.join(text.splitlines(keepends=True)[:2])
        assert native['mode'] == 'text_to_image'
        with connect(second) as c:
            restored = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                                (second['task'],)).fetchone()[0]
        assert co.catalog(TaskState.model_validate(restored['_task_execution']))[0]['artifact_id'] == row['artifact_id']
        handler._execute_tool_calls.assert_not_awaited()
    finally:
        client.close()


@pytest.mark.parametrize(('source', 'terminal_explanation'), [
    ('plain', False), ('marked', False), ('strict', False), ('plain', True), ('marked', True),
])
@pytest.mark.parametrize('interrupt', [False, True])
async def test_common_original_body_and_registration_survive_sql_restore(content_db, source, terminal_explanation, interrupt):
    r, p, h, q, wire, visible = await source_case(source)
    f = seed(content_db)
    r.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(f['task']), conversation_id=UUID(f['conv']),
        actor_user_id=UUID(f['user']), input_message_id=UUID(f['message']),
        execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id': f['user']}))
    r.task_id, r.conversation_id, r.turn_id = f['task'], f['conv'], f['turn']
    if r.skill_runtime is not None:
        r.skill_runtime.turn_id = f['turn']
        r.skill_runtime.composition = r.skill_runtime.composition.model_copy(update={'turn_id': f['turn']})
    p.execution_context = replace(p.execution_context, actor_user_id=f['user'], workspace_owner_id=f['user'],
        task_id=f['task'], conversation_id=f['conv'])
    q = replace(q, task_id=f['task'], conversation_id=f['conv'], user_id=f['user'],
        context_anchor=SimpleNamespace(input_message_id=f['message'], base_revision=0))
    r.checkpoint_base[rr.CONTEXT] = {'input_message_id': f['message'], 'requests': []}
    rr.freeze(r, q, {'kind': 'current', 'basis': 'current_input'})
    stopped, samples = False, 0
    sink, blocks = CollectingExecutionSink(), []

    async def checkpoint(point, payload):
        nonlocal stopped
        with connect(f) as c:
            if '_task_execution' in payload:
                result = save(c, f, payload, expected=payload.get('_task_execution_expected_revision', 0))
            else:
                result = c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                    (f['task'], f['token'], point.value, Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]
        if point is SafePoint.BEFORE_TOOL and interrupt and not stopped:
            stopped = True
            raise RuntimeError('after durable source checkpoint')
        return result

    r._replay_checkpoint_callback = checkpoint

    async def model(**kwargs):
        nonlocal samples
        samples += 1
        assert samples == 1
        yield StreamChunk(content=wire)
        if terminal_explanation:
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='after-body',
                name='respond_without_execution', arguments_delta=json.dumps(
                    {'purpose': 'explanation', 'text': '正文已在上方展示。'}))])
        yield StreamChunk(finish_reason='tool_calls' if terminal_explanation else 'stop')

    if interrupt:
        with pytest.raises(RuntimeError, match='durable source checkpoint'):
            await run_content_loop(r, p, h, q, model, blocks, sink=sink)
        with connect(f) as c:
            checkpoint_value = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (f['task'],)).fetchone()[0]
        assert checkpoint_value['_content_response_v1']['text'] == visible
        assert checkpoint_value['content_blocks'][0]['content_body_state'] == 'complete'
        r.checkpoint_base = copy.deepcopy(checkpoint_value)
        blocks[:] = copy.deepcopy(checkpoint_value['content_blocks'])
    _, blocks, totals = await run_content_loop(r, p, h, q, model, blocks, sink=sink)
    checkpoint_value = loaded(f)
    restored = TaskState.model_validate(checkpoint_value['_task_execution'])
    row, = co.catalog(restored)
    assert samples == 1 and totals.text == sink.text == visible
    assert checkpoint_value['content_blocks'][0]['text'] == visible
    assert checkpoint_value['content_blocks'][0]['content_body_state'] == 'complete'
    assert checkpoint_value['content_blocks'][0]['content_registration_state'] == 'committed'
    assert checkpoint_value['_content_response_v1']['text'] == visible
    _, doc, second = co.load(restored, ref(row, 2))
    selected = {**ref(row, 2), 'block_ids': [b.id for b in second.blocks if b.purpose != 'display']}
    compiled, _ = co.compile_input(restored, 'generate_image', {}, selected)
    assert compiled['mode'] == 'image_to_image' and compiled['resolution'] == '2K'
    assert not restored.operations
