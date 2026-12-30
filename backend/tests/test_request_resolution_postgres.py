"""Real scoped candidate reads and fenced target adoption, including no-op turns."""
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from services.task_execution import request_resolution as rr
from services.task_execution.followup import payload, FollowupObservation
from tests.test_content_objects_postgres import (
    content_db, dispatch_db, controls_db, followup_db, continuation_db, native_result_db,
    children_db, operation_db, task_db, composition_db, ecom_db, isolated_db,
)
from tests.test_task_execution_followup_reuse_postgres import new_turn, adopt
from tests.test_task_execution_user_changes_postgres import prepared
from tests.test_skill_composition_postgres import connect
from tests.test_content_objects_postgres import _saved_turn

@pytest.fixture(scope='module')
def resolution_db(content_db):
    yield content_db
    with psycopg.connect(content_db) as c:
        c.execute("UPDATE tasks SET status='completed' WHERE id IN (SELECT task_id FROM conversation_turn_checkpoints WHERE state ? '_request_context_v1')")


def chain(dsn):
    a, cp = prepared(dsn, binding_version=3)
    # Match the outer Actor commit: seed() alone leaves its first input pending.
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE messages SET status='completed',context_revision=1 WHERE id=%s", (a['message'],))
    old, b, _, _, _ = new_turn(dsn, old=a, text='保留双本子构图，在横线内页增加银色蕾丝元素')
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE tasks SET request_params=%s WHERE id=%s", (Jsonb({'_ecom_workflow': {'intent': 'edit'}}), b['task']))
        c.execute("UPDATE conversation_turn_checkpoints SET state=state || %s WHERE task_id=%s", (Jsonb({'_ecom_workflow': {'intent': 'edit'}}), b['task']))
    _, current, source, _, _ = new_turn(dsn, old=b, text='没问题，开始生成吧')
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
    return a, b, current, source, snapshot


def test_unsubmitted_request_survives_beside_older_recoverable_task(resolution_db):
    a, b, current, source, snapshot = chain(resolution_db)
    # The original recovery query still finds A. The new context also includes B.
    assert source['state']['root_task_id'] == a['task']
    assert snapshot['input_message_id'] == current['message']
    row = next(r for r in snapshot['requests'] if r['message_id'] == b['message'])
    assert row['intent'] == 'edit' and not row['has_execution_state']
    assert row['text_excerpt'] == '保留双本子构图，在横线内页增加银色蕾丝元素'
    assert rr.active_request(snapshot) == b['message']


def test_authenticated_current_input_is_visible_before_outer_turn_commit(resolution_db):
    a, b, current, source, _ = chain(resolution_db)
    with psycopg.connect(resolution_db) as c:
        c.execute("UPDATE messages SET status='pending',context_revision=NULL,content=%s WHERE id=%s", (Jsonb([
            {'type': 'text', 'text': '改这张'}, {'type': 'image', 'name': 'quote.png'}]), current['message']))
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
    row = next(r for r in snapshot['requests'] if r['message_id'] == current['message'])
    assert row['images'] == [{'name': 'quote.png', 'client_reference': None, 'reference': {'message_id': current['message'], 'content_index': 1}}]
    assert snapshot['catalog_version'] == 2
    assert row['turn_number'] == 3
    assert {r['message_id']: r['turn_number'] for r in snapshot['requests']} == {a['message']: 1, b['message']: 2, current['message']: 3}
    assert row['source_sha256']


def test_quotes_and_new_uploads_are_recorded_in_their_actual_turn(resolution_db, monkeypatch):
    a, b, current, _, _ = chain(resolution_db)
    with psycopg.connect(resolution_db) as c:
        c.execute("UPDATE messages SET content=%s WHERE id=%s", (Jsonb([
            {'type': 'text', 'text': '用新图作主体，参考之前那张'},
            {'type': 'image', 'name': 'new.png'},
            {'type': 'image', 'name': 'quote.png', 'source_message_id': a['message'], 'source_content_index': 1},
        ]), current['message']))
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
    from tests.test_request_resolution import setup_case
    runtime, _, _, _, _ = setup_case()
    runtime.checkpoint_base[rr.CONTEXT] = snapshot
    monkeypatch.setattr(rr, 'groups', lambda _: [])
    row = rr.model_context(runtime)['current_turn']
    assert row['turn_number'] == 3
    assert [i['name'] for i in row['new_uploads']] == ['new.png']
    assert row['quoted_images'][0]['original_source']['turn_number'] == 1
    assert row['quoted_images'][0]['reference'] == {'message_id': current['message'], 'content_index': 2}
    assert row['selected_images'] == []  # A quote is not a model-selected base.


def test_turn_number_is_not_the_position_in_the_recent_twelve_requests(resolution_db):
    _, _, current, _, _ = chain(resolution_db)
    for index in range(12):
        _, current, _, _, _ = new_turn(resolution_db, old=current, text=f'独立讨论 {index}')
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
    assert len(snapshot['requests']) == 12
    assert [r['turn_number'] for r in snapshot['requests']] == list(range(15, 3, -1))


@pytest.mark.parametrize('fault', ['wrong_user', 'expired_lease', 'wrong_token', 'other_conversation'])
def test_request_catalog_keeps_identity_lease_and_conversation_scope(resolution_db, fault):
    a, b, current, source, snapshot = chain(resolution_db)
    if fault == 'expired_lease':
        with psycopg.connect(resolution_db) as c:
            c.execute("UPDATE tasks SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (current['task'],))
    with connect(current) as c:
        if fault == 'wrong_user':
            c.execute("SELECT set_config('app.actor_user_id',%s,true)", (str(uuid4()),))
        if fault == 'other_conversation':
            # An unrelated conversation's messages cannot leak into the catalog.
            from tests.test_skill_composition_postgres import seed
            other = seed(resolution_db)
            result = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
            assert other['message'] not in {r['message_id'] for r in result['requests']}
        else:
            with pytest.raises(psycopg.Error, match='REQUEST_CONTEXT_SCOPE_DENIED'):
                c.execute('SELECT read_agent_request_context(%s,%s)',
                          (current['task'], str(uuid4()) if fault == 'wrong_token' else current['token']))


@pytest.mark.asyncio
async def test_generic_confirmation_cannot_adopt_older_task_at_sql_boundary(resolution_db):
    a, b, *_ = await _saved_turn(resolution_db)
    _, current, source, *_ = await _saved_turn(resolution_db, current=b, request_text='没问题，开始生成吧')
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
        fresh = {'messages': [{'role': 'user', 'content': source['message']}], rr.CONTEXT: snapshot}
        c.execute("SELECT save_generation_checkpoint(%s,%s,'after_tool',%s)", (current['task'], current['token'], Jsonb(fresh)))
    observation = FollowupObservation(relation='continue', evidence=(source['message'],))
    merged = payload(source, fresh, task_id=current['task'], turn_id=current['turn'], model_round=1, usage={}, observation=observation)
    assert rr.KEY not in merged and merged[rr.CONTEXT] == snapshot
    with pytest.raises(psycopg.Error, match='TASK_FOLLOWUP_REFERENCE_REQUIRED'):
        with connect(current) as c:
            adopt(c, current, source, observation.model_dump(mode='json'), merged)
    with psycopg.connect(resolution_db) as c:
        for task in (a, b):
            assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s', (task['task'],)).fetchone()[0]) == task['task']
        assert c.execute('SELECT count(*) FROM agent_task_events WHERE continuation_task_id=%s', (current['task'],)).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_incomplete_image_preparation_is_rejected_at_write(resolution_db):
    old, *_ = await _saved_turn(resolution_db)
    with pytest.raises(psycopg.Error, match='TASK_IMAGE_PREPARATION_INVALID'):
        with psycopg.connect(resolution_db) as c:
            c.execute("UPDATE conversation_turn_checkpoints SET state=state || %s WHERE task_id=%s",
                      (Jsonb({'_inline_media_action': {'call_id': 'original-window-only'}}), old['task']))
    with psycopg.connect(resolution_db) as c:
        assert not c.execute("SELECT state ? '_inline_media_action' FROM conversation_turn_checkpoints WHERE task_id=%s",
                             (old['task'],)).fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['valid', 'wrong_revision', 'wrong_item', 'changed_payload'])
async def test_explicit_saved_content_can_still_adopt_its_exact_version(resolution_db, fault):
    from services.task_execution.reducer import digest
    from tests.model_update_fixtures import call
    from tests.test_request_window_unification import paired_attempt

    old, current, source, doc, *_ = await _saved_turn(resolution_db, request_text='回到前面的方案，执行第二条')
    with connect(current) as c:
        snap = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
        ref = dict(artifact_id=doc['artifact_id'], revision=doc['revision'] + int(fault == 'wrong_revision'),
                   item_index=100 if fault == 'wrong_item' else 2)
        calls = [call('generate_image', {'content_source': ref}, 'second')]
        revision = digest([current['task'], current['message'], str(snap['context_revision'] or ''), []])
        proposal = dict(phase='proposed', calls=calls, calls_sha256=digest(calls), input_revision=revision,
                        handoff_root_task_id=old['task'], owner_task_id=current['task'])
        fresh = {'messages': [{'role': 'user', 'content': source['message']}], rr.CONTEXT: snap,
                 '_content_response_v1': proposal, 'next_model_round': 2, 'safe_point': 'after_tool'}
        paired_attempt(fresh, calls, owner=current['task'], root=old['task'], revision=revision,
                       source_sha256=source['source_sha256'], relation='amend')
        c.execute("SELECT save_generation_checkpoint(%s,%s,'after_tool',%s)", (current['task'], current['token'], Jsonb(fresh)))
    observation = FollowupObservation(relation='amend', evidence=(source['message'],))
    merged = payload(source, fresh, task_id=current['task'], turn_id=current['turn'], model_round=2, usage={}, observation=observation)
    assert '_inline_media_action' not in merged and '_request_response_v1' not in merged
    if fault == 'changed_payload':
        merged['_task_followup_input_checkpoint']['_content_response_v1']['calls'][0]['arguments'] = '{}'

    def transfer():
        with connect(current) as c:
            return adopt(c, current, source, observation.model_dump(mode='json'), merged)

    if fault == 'valid':
        result = transfer()
        assert result['outcome'] == 'saved'
        assert transfer()['payload'] == result['payload']
        assert result['payload']['_task_followup_input_checkpoint']['_content_response_v1'] == proposal
    else:
        with pytest.raises(psycopg.Error, match='CONTENT_ADOPTION_|TASK_FOLLOWUP_'):
            transfer()
    with connect(current) as c:
        owner = c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s', (old['task'],)).fetchone()[0]
        assert str(owner) == (current if fault == 'valid' else old)['task']
        assert not c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s', (current['task'],)).fetchone()[0]


async def test_regeneration_scope_survives_actor_checkpoint(resolution_db):
    from types import SimpleNamespace
    from core.local_db import AsyncLocalDBClient
    from services.task_execution.database_scope import task_database
    from services.task_execution.request_catalog import bind_regeneration

    old, new, current, source, _ = chain(resolution_db)
    with psycopg.connect(resolution_db) as c:
        c.execute('UPDATE messages SET content=(SELECT content FROM messages WHERE id=%s) WHERE id=%s',
                  (old['message'], new['message']))
        c.execute('UPDATE tasks SET request_params=%s WHERE id=%s',
                  (Jsonb(dict(operation='regenerate', _regenerated_input_id=old['message'])), new['task']))
    with connect(current) as c:
        snapshot = c.execute('SELECT read_agent_request_context(%s,%s)', (current['task'], current['token'])).fetchone()[0]
    client = AsyncLocalDBClient(psycopg.conninfo.make_conninfo(resolution_db, user='everydayai'),
                                min_size=1, max_size=1)
    await client.open()
    try:
        scoped = task_database(client, SimpleNamespace(actor_user_id=current['user'], org_id=None))
        await bind_regeneration(scoped, snapshot, dict(user_id=current['user'], conversation_id=current['conv']))
    finally:
        await client.close()
    assert snapshot['regenerated_source_tasks'] == [old['task']]
    fresh = {'messages': [{'role': 'user', 'content': source['message']}], rr.CONTEXT: snapshot}
    with connect(current) as c:
        c.execute("SELECT save_generation_checkpoint(%s,%s,'after_tool',%s)", (current['task'], current['token'], Jsonb(fresh)))
        persisted = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                              (current['task'],)).fetchone()[0]
    assert persisted[rr.CONTEXT] == snapshot
    merged = payload(source, persisted, task_id=current['task'], turn_id=current['turn'], model_round=1,
                     usage={}, observation=FollowupObservation(relation='continue', evidence=(source['message'],)))
    assert merged[rr.CONTEXT] == merged['_task_followup_input_checkpoint'][rr.CONTEXT] == snapshot
