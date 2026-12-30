"""Repeated pause/resume under the real controller and both reviewed snapshot bodies."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_task_execution_controls_postgres import (
    controls_db, continuation_db, children_db, operation_db, task_db, composition_db,
    ecom_db, isolated_db, finished, enqueue, bundle_for, connect, control, ROOT,
)
from tests.test_task_execution_continuation_postgres import claim_internal

UP = ROOT / 'migrations/400_actor_pause_cycle.sql'
DOWN = ROOT / 'migrations/rollback/400_actor_pause_cycle_rollback.sql'
APPEND = 'append_conversation_control_command(uuid,uuid,uuid,text,text,jsonb)'
LEGACY = 'agent_task_legacy_pause_generation_turn_owned'
CALL = "SELECT append_conversation_control_command(%s,%s,%s,'pause',%s,%s,NULL)"


def installed(c):
    return c.execute("""
        SELECT oid, proowner, proacl, prosecdef, proconfig, prosrc
        FROM pg_proc WHERE oid IN (%s::regprocedure, %s::regprocedure)
            OR proname IN ('materialize_actor_cancel_snapshot', 'materialize_actor_pause_snapshot')
        ORDER BY oid
    """, (APPEND, LEGACY + '(uuid,uuid,text)')).fetchall()


def setup_schema(c, production):
    # The fixture creates 239's append as the bootstrap superuser.
    c.execute(f'ALTER FUNCTION {APPEND} OWNER TO everydayai')
    for action in ('pause', 'cancel'):
        c.execute(f'ALTER FUNCTION materialize_actor_{action}_snapshot(uuid) OWNER TO everydayai')
    read = (ROOT / 'migrations/138_conversation_control_events.sql').read_text()
    name = 'CREATE OR REPLACE FUNCTION read_conversation_control_commands('
    c.execute(name + read.split(name)[1].split('$$;')[0] + '$$;')
    if production:
        live = (ROOT / 'tests/fixtures/conversation_actor_live_control_variants.sql').read_text()
        source = live[live.index('CREATE OR REPLACE FUNCTION public.pause_generation_turn_owned'):]
        c.execute(source.split('ALTER FUNCTION')[0].replace('pause_generation_turn_owned', LEGACY))


@pytest.mark.asyncio
@pytest.mark.parametrize('production', [False, True])
async def test_two_pauses(controls_db, monkeypatch, production):
    f, state, child, event = await finished(controls_db, monkeypatch, downstream=True)
    queued = enqueue(f, state, event)
    task, claim, payload, _ = bundle_for(f, queued['task_id'])
    tid = claim.task_id
    key = 'pause:' + tid

    def send(attempt):
        body = {'reason': 'user_pause', 'user_id': f['user']}
        if attempt is not None:
            body['execution_attempt'] = attempt
        with connect(f) as c:
            return c.execute(CALL, (f['conv'], tid, task['turn_id'], key, Jsonb(body))).fetchone()[0]

    with psycopg.connect(controls_db) as c:
        original = c.execute("SELECT pg_get_functiondef(%s::regprocedure)", (LEGACY + "(uuid,uuid,text)",)).fetchone()[0]
        setup_schema(c, production)
        before = installed(c)
    with connect(f) as c:
        result = c.execute('SELECT apply_agent_image_continuation(%s,%s,%s,%s)',
                           (tid, claim.execution_token, state.revision, Jsonb(payload))).fetchone()[0]
        assert result['outcome'] == 'saved'
    legacy = send(None)
    with pytest.raises(psycopg.errors.RaiseException, match='ACTOR_PAUSE_CYCLE_UNSUPPORTED'):
        with psycopg.connect(controls_db) as c:
            c.execute(original.replace('END;', '-- unreviewed body\nEND;'))
            c.execute(UP.read_text())
    with psycopg.connect(controls_db) as c:
        assert installed(c) == before
        c.execute(UP.read_text())
        after = installed(c)
        assert len(after) == 4
        assert [r[:-1] for r in before] == [r[:-1] for r in after]

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connect(f) as c:
            c.execute(CALL.replace('NULL)', '%s)'),
                      (f['conv'], tid, task['turn_id'], key, Jsonb({}), uuid4()))
    ids = []
    for cycle in range(2):
        assert control(f, 'pause')['outcome'] == 'delegate'
        attempt = task['execution_attempt']
        assert send(attempt - 1)['outcome'] == 'stale_attempt'
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(send, [attempt, attempt])
        assert a['event_id'] == b['event_id'] == send(None)['event_id']
        if cycle == 0:
            assert a['event_id'] == legacy['event_id']
        else:
            assert a['already_enqueued'] != b['already_enqueued']
            with pytest.raises(psycopg.errors.RaiseException, match='ACTOR_PAUSE_CYCLE_PENDING'):
                with psycopg.connect(controls_db) as c:
                    c.execute(DOWN.read_text())
            prior = claim
            with psycopg.connect(controls_db) as c:
                c.execute("UPDATE tasks SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=%s", (tid,))
            task, claim = claim_internal(f, tid)
            assert task['execution_attempt'] > attempt
            with connect(f) as c:
                stale = c.execute("SELECT pause_generation_turn_owned(%s,%s,'user_pause')",
                                  (tid, prior.execution_token)).fetchone()[0]
                assert stale['outcome'] == 'ownership_lost'
            assert send(attempt)['outcome'] == 'stale_attempt'
            assert send(task['execution_attempt'])['event_id'] == a['event_id']
        ids.append(a['event_id'])
        with connect(f) as c:
            pending = c.execute('SELECT read_conversation_control_commands(%s,%s,50)',
                                (tid, claim.execution_token)).fetchone()[0]
            assert len(pending) == 1 and pending[0]['event_type'] == 'pause'
            pause = "SELECT pause_generation_turn_owned(%s,%s,'user_pause')"
            assert c.execute(pause, (tid, claim.execution_token)).fetchone()[0]['outcome'] == 'paused'
            assert c.execute('SELECT resume_paused_generation_turn(%s,%s,NULL)',
                             (tid, f['user'])).fetchone()[0]['outcome'] == 'enqueued'
        task, claim = claim_internal(f, tid)
    assert ids[0] != ids[1]
    with psycopg.connect(controls_db) as c:
        c.execute(DOWN.read_text())
        assert installed(c) == before
        rows = c.execute("""SELECT id::text FROM conversation_control_events
            WHERE task_id=%s AND event_type='pause' AND status='applied'
            ORDER BY event_sequence""", (tid,)).fetchall()
        assert [row[0] for row in rows] == ids
        c.execute(original)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['pause', 'cancel'])
async def test_jsonb_preserves_existing_blocks_and_completed_messages(controls_db, monkeypatch, action):
    f, state, _, event = await finished(controls_db, monkeypatch, downstream=True)
    queued = enqueue(f, state, event)
    task, claim, _, _ = bundle_for(f, queued['task_id'])
    tid = claim.task_id
    mid = task['assistant_message_id']
    blocks = [{'type': 'text', 'text': '保留原稿'}]
    with psycopg.connect(controls_db) as c:
        setup_schema(c, False)
        before = installed(c)
        c.execute('ALTER TABLE messages ALTER COLUMN content TYPE jsonb USING to_jsonb(content)')
        c.execute(UP.read_text())
        c.execute("UPDATE tasks SET accumulated_blocks='[]', accumulated_content='' WHERE id=%s", (tid,))
        c.execute("UPDATE messages SET status='pending', content=%s WHERE id=%s", (Jsonb(blocks), mid))
        call = f'SELECT materialize_actor_{action}_snapshot(%s)'
        result = c.execute(call, (tid,)).fetchone()[0]
        assert result['saved']
        def read():
            return c.execute("SELECT content FROM messages WHERE id=%s", (mid,)).fetchone()[0]
        value = read()
        assert value == result['content'] and value[0] == blocks[0]
        assert value[-1]['type'] == 'interrupt_marker'
        assert value[-1]['reason'] == 'user_' + action
        c.execute("UPDATE messages SET status='completed', content=%s WHERE id=%s", (Jsonb(blocks), mid))
        assert c.execute(call, (tid,)).fetchone()[0] == {'saved': False, 'reason': 'already_completed'}
        assert read() == blocks
        c.execute(DOWN.read_text())
        assert installed(c) == before
        c.rollback()  # Keep the original text schema for the shared fixture.
