"""Resume fencing under actual PostgreSQL lock contention. Socket-only fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from tests.test_scheduled_notifications_postgres import (
    MIGRATIONS, configured, environment, monitor_db, postgres_socket,  # noqa: F401
)
from tests.test_scheduled_task_upgrade_postgres import taskrow
from services.permissions.checker import PermissionChecker

CHECK_GRANT = PermissionChecker.check

RPC = 'commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)'
UP = (MIGRATIONS / '414_scheduled_resume_deadline.sql').read_text()
DOWN = (MIGRATIONS / 'rollback/414_scheduled_resume_deadline_rollback.sql').read_text()


@pytest.fixture
def gate(monitor_db):
    conn, env = monitor_db
    for name in ('248_change_sets', '254_scheduled_task_direct_submission'):
        conn.execute((MIGRATIONS / (name + '.sql')).read_text())
    conn.execute("DO $$ BEGIN IF to_regrole('everydayai_owner') IS NULL THEN CREATE ROLE everydayai_owner; END IF; END $$")
    conn.execute('GRANT CREATE ON SCHEMA public TO everydayai')
    conn.execute('ALTER FUNCTION transition_change_set(uuid,uuid,text,text,text,text,text,jsonb) OWNER TO everydayai')
    conn.execute('ALTER FUNCTION ' + RPC + ' OWNER TO everydayai')
    conn.execute((MIGRATIONS / '410_change_set_commit_gate.sql').read_text())
    conn.commit()
    return conn, env


def definition(conn):
    return conn.execute('SELECT oid, proowner, proacl::text, pg_get_functiondef(oid) FROM pg_proc WHERE oid=%s::regprocedure',
                        (RPC,)).fetchone()


def test_deadline_upgrade_rollback_and_drift(gate):
    db, _ = gate
    original = definition(db)
    db.execute(UP)
    db.execute(UP)
    assert definition(db)[:3] == original[:3]
    assert 'clock_timestamp()' in definition(db)[3]
    db.execute(DOWN)
    db.execute(DOWN)
    assert definition(db) == original
    with pytest.raises(psycopg.Error, match='SCHEDULED_RESUME_DEFINITION_DRIFT'), db.transaction():
        db.execute('ALTER FUNCTION ' + RPC + ' SET work_mem TO 4096')
        db.execute(UP)
    with pytest.raises(psycopg.Error, match='SCHEDULED_RESUME_PERMISSION_DRIFT'), db.transaction():
        db.execute('GRANT EXECUTE ON FUNCTION ' + RPC + ' TO PUBLIC')
        db.execute(UP)


def proposal(db, env, seconds):
    task = taskrow(db, env.task)
    change, key = uuid4(), str(uuid4())
    when = db.execute("SELECT clock_timestamp() + %s * interval '1 second'", (seconds,)).fetchone()[0]
    doc = json.dumps({'next_run_at': when.isoformat(), 'schedule_type': 'daily',
                      'execution_policy': task['execution_policy']})
    db.execute("""INSERT INTO change_sets(id,org_id,resource_type,resource_id,operation,base_revision,
                 proposed_snapshot,status,idempotency_key,created_by)
                 VALUES (%s,%s,'scheduled_task',%s,'resume',%s,%s,'committing',%s,%s)""",
               (change, env.org, str(env.task), str(task['revision']), doc, key, str(env.actor)))
    db.execute("""INSERT INTO change_events(change_set_id,org_id,sequence,event_type,from_status,to_status,actor_id,actor_type)
                  VALUES (%s,%s,1,'confirmed','awaiting_approval','committing',%s,'user')""",
               (change, env.org, str(env.actor)))
    db.commit()
    return (change, env.org, env.actor, env.task, 'resume', task['revision'], doc, key), when


def commit(db, params):
    return db.execute('SELECT commit_scheduled_task_changeset(%s,%s,%s,%s,%s,%s,%s,%s)', params).fetchone()[0]


def wait_for_lock(db, pid):
    end = monotonic() + 4
    while monotonic() < end:
        if db.execute("SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))", (pid,)).fetchone()[0]:
            return
        sleep(0.01)
    pytest.fail("resume did not wait for the task row")


def test_deadline_after_lock_wait_and_duplicate(gate):
    db, env = gate
    db.execute(UP)
    params, when = proposal(db, env, 1)
    with env.pool.connection(privileged=True) as other, ThreadPoolExecutor(1) as workers:
        db.execute("SELECT id FROM scheduled_tasks WHERE id=%s FOR UPDATE", (env.task,))
        result = workers.submit(commit, other, params)
        try:
            wait_for_lock(db, other.info.backend_pid)
            db.execute('SELECT pg_sleep_until(%s)', (when,))
        finally:
            db.commit()
        assert result.result(timeout=3) == {'outcome': 'conflict', 'reason': 'resume_time_invalid'}
    assert taskrow(db, env.task)['revision'] == params[5]
    assert db.execute('SELECT count(*) FROM scheduled_task_change_receipts').fetchone()[0] == 0
    valid, end = proposal(db, env, 1)
    assert commit(db, valid)['outcome'] == 'resumed'
    db.execute('SELECT pg_sleep_until(%s)', (end,))
    assert commit(db, valid)['outcome'] == 'duplicate'
    assert db.execute('SELECT count(*) FROM scheduled_task_change_receipts').fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [True, False])
@pytest.mark.parametrize("operation", ["resume", "delete"])
async def test_resume_rechecks_current_authority_after_task_lock(gate, revoked, monkeypatch, operation):
    import asyncio
    from unittest.mock import AsyncMock
    from core.local_db import LocalDBClient
    from services.changeset.contracts import AuthorizeRequest, ChangeSetContext, CommitRequest
    from services.permissions import checker
    from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeAdapter

    db, env = gate
    db.execute(UP)
    db.execute("""CREATE TABLE public.org_positions(id uuid PRIMARY KEY, code text);
                  CREATE TABLE public.org_member_assignments(id uuid PRIMARY KEY, user_id uuid, org_id uuid,
                      department_id uuid, position_id uuid, job_title text, data_scope text, data_scope_dept_ids uuid[],
                      perm_version int, is_primary boolean)""")
    position = uuid4()
    db.execute("INSERT INTO org_positions VALUES (%s,'boss')", (position,))
    db.execute("""INSERT INTO org_member_assignments(id,user_id,org_id,position_id,perm_version,is_primary)
                  VALUES (%s,%s,%s,%s,1,true)""", (uuid4(), env.actor, env.org, position))
    if operation == "delete":
        from tests.test_scheduled_archive_postgres import install, deletion
        install(db)
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS status text DEFAULT 'active'")
        db.execute("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS status text DEFAULT 'active'")
        params = deletion(db, env)
    else:
        params, _ = proposal(db, env, 120)
    ctx = ChangeSetContext(id=str(params[0]), org_id=str(env.org), resource_type='scheduled_task',
                           resource_id=str(env.task), operation=operation, base_revision=str(params[5]),
                           base_snapshot={'schedule_type': 'daily'}, proposed_snapshot=json.loads(params[6]),
                           patch=(), diff={}, policy_snapshot={})
    client = LocalDBClient(db.info.dsn)
    monkeypatch.setattr(PermissionChecker, "check", CHECK_GRANT)
    monkeypatch.setattr(checker, '_checker_instance', checker.PermissionChecker(client))
    adapter = ScheduledTaskChangeAdapter(client, user_id=str(env.actor), org_id=str(env.org))
    # Isolate the task.edit grant; this suite never executes a scheduled tool.
    adapter._check_execution_scope = AsyncMock(return_value=())
    try:
        request = CommitRequest(context=ctx, idempotency_key=params[7])
        assert (await adapter.authorize(AuthorizeRequest(context=ctx, actor_id=str(env.actor), actor_type="user"))).allowed
        db.execute("SELECT id FROM scheduled_tasks WHERE id=%s FOR UPDATE", (env.task,))
        pending = asyncio.create_task(adapter.commit(request))
        try:
            async with asyncio.timeout(4):
                while not db.execute("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                           WHERE datname=current_database() AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]:
                    await asyncio.sleep(0.01)
            if revoked:
                db.execute("UPDATE org_member_assignments SET is_primary=false,perm_version=2")
        finally:
            db.commit()
        result = await pending
        assert result.applied is not revoked
        if revoked:
            assert result.conflict['reason'] == 'permission_revoked'
            adapter._check_execution_scope.assert_not_awaited()
        elif operation == "delete":
            adapter._check_execution_scope.assert_not_awaited()
            assert result.receipt["retention"] == "archived"
        else:
            adapter._check_execution_scope.assert_awaited_once()
        assert taskrow(db, env.task)['revision'] == params[5] + int(not revoked)
        assert db.execute('SELECT count(*) FROM scheduled_task_change_receipts').fetchone()[0] == int(not revoked)
    finally:
        client.pool.close()


def test_legacy_delete_history_fks_are_still_cascades_without_deleting(gate):
    db, _ = gate
    db.execute(UP)
    rows = db.execute("""SELECT conrelid::regclass::text, confdeltype
                         FROM pg_constraint WHERE contype='f'
                         AND confrelid='public.scheduled_tasks'::regclass""").fetchall()
    cascading = {table for table, action in rows if action == 'c'}
    assert {'scheduled_task_runs', 'scheduled_task_deliveries', 'scheduled_task_execution_events'} <= cascading
