"""Synthetic scheduling data in a disposable PostgreSQL socket cluster."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from tests.test_scheduled_resume_deadline import (
    MIGRATIONS, UP, commit, configured, definition, environment, gate, monitor_db,  # noqa: F401
    postgres_socket, proposal, taskrow, wait_for_lock,  # noqa: F401
)

ARCHIVE = (MIGRATIONS / "416_scheduled_task_archive.sql").read_text()
DOWN = (MIGRATIONS / "rollback/416_scheduled_task_archive_rollback.sql").read_text()


def install(db):
    db.execute(UP)
    db.execute("""ALTER TABLE scheduled_tasks OWNER TO everydayai;
                  ALTER TABLE scheduled_task_deliveries OWNER TO everydayai;
                  ALTER TABLE scheduled_task_change_receipts OWNER TO everydayai;
                  ALTER TABLE scheduled_task_deliveries ADD COLUMN delivery_evidence jsonb;""")
    prior = definition(db)
    db.execute(ARCHIVE)
    db.execute(ARCHIVE)
    assert definition(db)[:3] == prior[:3]
    return prior


def deletion(db, env):
    args, _ = proposal(db, env, 120)
    db.execute("UPDATE change_sets SET operation='delete',diff=jsonb_build_object('archive_contract_version',1) WHERE id=%s", (args[0],))
    db.commit()
    return (*args[:4], 'delete', *args[5:])


def history(db, env, state):
    run, draft = uuid4(), uuid4()
    db.execute("""INSERT INTO scheduled_task_runs(id,task_id,org_id,status,result_text)
               VALUES(%s,%s,%s,'success','private')""", (run, env.task, env.org))
    db.execute("""INSERT INTO scheduled_task_drafts(id,org_id,user_id,definition,config_hash,status,confirmed_task_id)
                  VALUES(%s,%s,%s,'{}','fixture','confirmed',%s)""", (draft, env.org, env.actor, env.task))
    db.execute("""INSERT INTO scheduled_task_preflight_runs(draft_id,org_id,config_hash,
                  definition_snapshot,plan_snapshot,policy_snapshot,status)
                  VALUES(%s,%s,'fixture','{}','{}','{}','passed')""", (draft, env.org))
    db.execute("""INSERT INTO scheduled_task_execution_events(org_id,execution_kind,execution_id,task_id,event_type,status)
                  VALUES(%s,'run',%s,%s,'check','success')""", (env.org, run, env.task))
    delivery(db, env, run, state)
    return run


def delivery(db, env, run, state):
    db.execute("""INSERT INTO scheduled_task_deliveries(run_id,task_id,org_id,delivery_key,
               target_context,payload,status,delivery_evidence) VALUES(%s,%s,%s,%s,'{}','{}',%s,%s)""",
               (run, env.task, env.org, str(uuid4()), 'dead' if state == 'reserved' else state,
                '{"state":"reserved"}' if state == 'reserved' else None))


def test_archive_upgrade_and_safe_rollback(gate):
    db, _ = gate
    original = install(db)
    db.execute(DOWN)
    db.execute(DOWN)
    assert definition(db) == original


def test_archive_keeps_five_histories_and_refuses_restart(gate):
    db, env = gate
    install(db)
    run = history(db, env, 'delivered')
    params = deletion(db, env)
    before = taskrow(db, env.task)
    receipt = commit(db, params)
    assert receipt['retention'] == 'archived' and receipt['outcome'] == 'deleted'
    assert commit(db, params)['result']['archived_at'] == receipt['archived_at']
    archived = taskrow(db, env.task)
    assert archived['archived_at'] == receipt['archived_at'] and archived['archived_change_id'] == str(params[0])
    assert archived['revision'] == before['revision'] + 1 and archived['config_revision'] == before['config_revision']
    assert archived['status'] == 'paused' and not archived['schedule_enabled'] and not archived['next_run_at']
    for name in ('runs', 'deliveries', 'drafts', 'preflight_runs', 'execution_events'):
        assert db.execute(f'SELECT count(*) FROM scheduled_task_{name}').fetchone()[0] == 1
    assert db.execute('SELECT result_text FROM scheduled_task_runs WHERE id=%s', (run,)).fetchone()[0] == 'private'
    assert not db.execute("SELECT * FROM claim_due_tasks(now()+interval '10 days',10)").fetchall()
    with pytest.raises(psycopg.Error, match="ARCHIVED"), db.transaction():
        db.execute('SELECT claim_scheduled_task_now(%s,%s)', (env.task, env.org))
    with pytest.raises(psycopg.Error, match="ARCHIVED"), db.transaction():
        delivery(db, env, run, 'pending')
    with pytest.raises(psycopg.Error, match="ARCHIVED"), db.transaction():
        db.execute('UPDATE scheduled_tasks SET archived_at=NULL,archived_change_id=NULL WHERE id=%s', (env.task,))
    with pytest.raises(psycopg.Error, match="COMPATIBLE_RUNTIME_REQUIRED"), db.transaction():
        db.execute(DOWN)


@pytest.mark.parametrize('state', ['pending', 'delivering', 'reserved'])
def test_unsettled_delivery_preserves_task(gate, state):
    db, env = gate
    install(db)
    history(db, env, state)
    params = deletion(db, env)
    assert commit(db, params)['reason'] == 'task_delivery_pending'
    assert taskrow(db, env.task)['archived_at'] is None
    assert not db.execute('SELECT 1 FROM scheduled_task_change_receipts').fetchall()


def test_archive_waits_for_delivery_insert_then_refuses(gate):
    db, env = gate
    install(db)
    run = history(db, env, 'delivered')
    params = deletion(db, env)
    with env.pool.connection(privileged=True) as other, ThreadPoolExecutor(1) as workers:
        delivery(db, env, run, 'pending')
        pending = workers.submit(commit, other, params)
        try:
            wait_for_lock(db, other.info.backend_pid)
        finally:
            db.commit()
        assert pending.result(timeout=4)['reason'] == 'task_delivery_pending'


def test_archive_is_atomic_and_old_draft_cannot_recreate_or_mix_names(gate):
    db, env = gate
    install(db)
    run = history(db, env, 'dead')
    params = deletion(db, env)
    with db.transaction(force_rollback=True):
        assert commit(db, params)['outcome'] == 'deleted'
    assert not taskrow(db, env.task)['archived_at']
    assert not db.execute('SELECT 1 FROM scheduled_task_change_receipts').fetchall()
    assert commit(db, params)['retention'] == 'archived'
    draft = db.execute('SELECT id FROM scheduled_task_drafts WHERE confirmed_task_id=%s', (env.task,)).fetchone()[0]
    old = db.execute("""SELECT confirm_scheduled_task_draft(%s,%s,%s,'fixture',%s,now())""",
                     (draft, env.org, env.actor, uuid4())).fetchone()[0]
    assert old == {'outcome': 'confirmed', 'task_id': str(env.task)}
    same_name = uuid4()
    db.execute("""INSERT INTO scheduled_tasks(id,org_id,user_id,name,prompt,cron_expr,push_target,execution_policy)
                  SELECT %s,org_id,user_id,name,prompt,cron_expr,push_target,execution_policy
                    FROM scheduled_tasks WHERE id=%s""", (same_name, env.task))
    assert not taskrow(db, same_name)['archived_at']
    assert taskrow(db, env.task)['archived_at']
    assert db.execute('SELECT task_id FROM scheduled_task_runs WHERE id=%s', (run,)).fetchone()[0] == env.task
    assert not db.execute('SELECT 1 FROM scheduled_task_runs WHERE task_id=%s', (same_name,)).fetchall()


def test_archive_requires_explicit_approval_and_idle_task(gate):
    db, env = gate
    install(db)
    params = deletion(db, env)
    with db.transaction(force_rollback=True):
        db.execute("UPDATE change_events SET from_status='preflighting' WHERE change_set_id=%s", (params[0],))
        assert commit(db, params)['reason'] == 'delete_confirmation_required'
    db.execute("SELECT claim_scheduled_task_now(%s,%s)", (env.task, env.org))
    assert commit(db, params)['reason'] == 'task_running'
    assert not taskrow(db, env.task)['archived_at']
    assert not db.execute('SELECT 1 FROM scheduled_task_change_receipts').fetchall()


def test_pre_archive_confirmation_rejected_but_existing_receipt_still_replays(gate):
    db, env = gate
    install(db)
    args = deletion(db, env)
    db.execute("UPDATE change_sets SET diff='{}' WHERE id=%s", (args[0],))
    assert commit(db, args) == {"outcome": "conflict", "reason": "delete_contract_outdated"}
    assert not taskrow(db, env.task)["archived_at"]
    assert not db.execute("SELECT 1 FROM scheduled_task_change_receipts").fetchall()
    # A receipt from before the upgrade still wins. It must never be relabelled as an archive.
    db.execute("""INSERT INTO scheduled_task_change_receipts(org_id,change_set_id,idempotency_key,task_id,
                operation,base_revision,new_revision,result) VALUES(%s,%s,%s,%s,'delete',%s,%s,
                jsonb_build_object('task_id',%s::uuid,'outcome','deleted','new_revision',%s::bigint))""",
                (env.org,args[0],args[-1],env.task,args[5],args[5]+1,env.task,args[5]+1))
    replay = commit(db, args)
    assert replay["outcome"] == "duplicate" and replay["result"]["outcome"] == "deleted"
    assert "retention" not in replay["result"]
    assert not taskrow(db, env.task)["archived_at"]
    assert db.execute("SELECT count(*) FROM scheduled_task_change_receipts").fetchone()[0] == 1


def test_managed_pool_requires_final_scheduled_rpc_and_original_permissions(gate):
    """Run the actual signed probe's two change-set checks on their migrated catalog."""
    from core.release_pool import _probe
    from tests.test_scheduled_resume_deadline import RPC

    db, _ = gate
    probe = _probe()
    targets = probe[probe.index("targets(sig,sha) AS"):probe.index(", evidence AS")]
    checks = probe[probe.index("checks410 AS"):probe.index(", objects(")]
    query = f"WITH {targets}, {checks} SELECT count(*) = 2 AND bool_and(good IS TRUE) FROM checks410"

    def accepted():
        return db.execute(query).fetchone()[0]

    assert not accepted()  # 410
    install(db)
    assert accepted()  # 416
    with db.transaction(force_rollback=True):
        db.execute("GRANT EXECUTE ON FUNCTION " + RPC + " TO PUBLIC")
        assert not accepted()
    with db.transaction(force_rollback=True):
        db.execute("ALTER FUNCTION " + RPC + " SET work_mem TO 4096")
        assert not accepted()
    db.execute(DOWN)
    assert not accepted()  # 414
