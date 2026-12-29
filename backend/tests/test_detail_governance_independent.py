"""Independent differential checks on the socket-only disposable Postgres cluster.

Every actor operation gets a new DB session. No model, remote DB, or provider
is used. The direct SQL edits below only synthesize legacy states and time.
"""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from pathlib import Path
import time
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_ecommerce_recovery_postgres import ecom_db
from tests.test_detail_page_generation_postgres import page_db, scoped, seed, ready_item
from tests.test_detail_page_delivery_recovery import delivery_db, due, job_claim, opt_in, settle

MIGRATIONS = Path(__file__).parents[1] / 'migrations'


def claim(dsn, user, plan):
    token = str(uuid4())
    with scoped(dsn, user) as db:
        result = db.execute('SELECT claim_ecom_image_plan(%s,NULL,%s,600)', (plan, token)).fetchone()[0]
    return token if result['claimed'] else None


def fail_precheck(dsn, user, plan, lease):
    with scoped(dsn, user) as db:
        db.execute("SELECT fail_ecom_plan(%s,%s,1,'failed',%s)",
                   (plan, lease, Jsonb({'code': 'ANALYSIS_MEDIA_TIMEOUT'})))


def failed_case(dsn):
    user, project, run, plan = seed(dsn)
    opt_in(dsn, plan)
    lease = claim(dsn, user, plan)
    assert lease
    fail_precheck(dsn, user, plan, lease)
    return user, project, run, plan


def recover(dsn, user, plan):
    with scoped(dsn, user) as db:
        source = db.execute("""
            SELECT coalesce(recovery_state->>'window_task_id', 'initial') || ':'
                || jsonb_array_length(stage_attempts)::text || ':' || current_stage::text
            FROM ecom_image_plans WHERE id=%s
        """, (plan,)).fetchone()[0]
    result = job_claim(dsn, user, plan, 'plan', source)
    if result['outcome'] == 'blocked':
        return False
    assert result['outcome'] == 'waiting'
    due(dsn, plan, 'plan')
    job = job_claim(dsn, user, plan, 'plan', source)
    if job['outcome'] == 'blocked':
        return False
    assert job['outcome'] == 'execute'
    with scoped(dsn, user) as db:
        token = job['claim_token']
        saved = db.execute('SELECT resume_detail_delivery_plan(%s,%s)', (plan, token)).fetchone()[0]
        assert saved['status'] == 'resumed'
        assert db.execute("SELECT finish_detail_delivery_retry(%s,'plan',%s,'submitted','OK')",
                          (plan, token)).fetchone()[0]
    return True


def attempts_before_stop(dsn):
    user, project, run, plan = failed_case(dsn)
    for _ in range(6):
        if not recover(dsn, user, plan):
            break
        token = claim(dsn, user, plan)
        if not token:
            break
        fail_precheck(dsn, user, plan, token)
    with scoped(dsn, user) as db:
        return db.execute("""
            SELECT jsonb_array_length(stage_attempts),jsonb_array_length(recovery_state->'previous_windows'),
                   delivery_recovery#>>'{plan,attempts}',coalesce(recovery_state->'attempts','{}')
            FROM ecom_image_plans WHERE id=%s
        """, (plan,)).fetchone()


def interrupted(dsn):
    user, project, run, plan = seed(dsn)
    opt_in(dsn, plan)
    lease = claim(dsn, user, plan)
    attempt = str(uuid4())
    with scoped(dsn, user) as db:
        reservation = db.execute("SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)",
                                 (plan, lease, attempt)).fetchone()[0]
        assert reservation['outcome'] == 'execute'
    # Model dispatch is deliberately never performed. Simulate an interrupted
    # worker which was unable to record whether the provider accepted.
    with scoped(dsn, user) as db:
        db.execute("SELECT fail_ecom_plan(%s,%s,1,'failed',%s)",
                   (plan, lease, Jsonb({'code': 'ECOM_PAGE_WORKER_INTERRUPTED'})))
    return user, project, run, plan, attempt


@pytest.fixture(scope='module')
def baseline(delivery_db):
    for number in (286, 287, 288, 289, 290, 301, '303_detail', 375):
        with psycopg.connect(delivery_db) as db:
            db.execute(next(MIGRATIONS.glob(f'{number}_*.sql')).read_text())
    user, _, _, plan = failed_case(delivery_db)
    reclaimed = bool(claim(delivery_db, user, plan))
    actor, _, _, unknown, _ = interrupted(delivery_db)
    reopened = recover(delivery_db, actor, unknown)
    return delivery_db, reclaimed, reopened, attempts_before_stop(delivery_db)


def test_legacy_faults_are_reachable(baseline):
    _, reclaimed, reopened, attempts = baseline
    assert reclaimed and reopened
    assert attempts == (7, 6, '6', {})


@pytest.fixture(scope='module')
def guarded(baseline):
    dsn = baseline[0]
    with psycopg.connect(dsn) as db:
        db.execute((MIGRATIONS / '403_detail_execution_guard.sql').read_text())
        db.execute((MIGRATIONS / '404_detail_runtime_summary.sql').read_text())
    return dsn


def control(dsn, case, action='pause', epoch=0, request=None):
    user, project, run, plan = case
    with scoped(dsn, user) as db:
        return db.execute("SELECT control_detail_execution(%s,%s,%s,%s,%s,%s)",
                          (project, plan, run, action, request or uuid4(), epoch)).fetchone()[0]


def test_preflight_failures_stop_without_a_single_model_reservation(guarded):
    assert attempts_before_stop(guarded) == (3, 2, '2', {})
    user, _, _, plan = failed_case(guarded)
    assert claim(guarded, user, plan) is None
    with scoped(guarded, user) as db:
        assert db.execute("SELECT status, lease_token FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone() == ('failed', None)


@pytest.mark.parametrize('historical', [False, True])
def test_unresolved_reservation_blocks_manual_and_automatic_reissue(guarded, historical):
    user, project, run, plan, attempt = interrupted(guarded)
    if historical:
        with psycopg.connect(guarded) as db:
            db.execute("""UPDATE ecom_image_plans SET recovery_state=jsonb_build_object(
                'window_task_id',gen_random_uuid(), 'attempts','{}'::jsonb,
                'previous_windows',jsonb_build_array(recovery_state)) WHERE id=%s""", (plan,))
    with pytest.raises(psycopg.Error, match='ECOM_PLAN_EXECUTION_UNCERTAIN'):
        with scoped(guarded, user) as db:
            db.execute('SELECT resume_detail_page_plan(%s,%s,%s)', (project, plan, uuid4()))
    assert not recover(guarded, user, plan)
    with scoped(guarded, user) as db:
        status, state, guard = db.execute("""
            SELECT status,recovery_state,execution_guard FROM ecom_image_plans WHERE id=%s
        """, (plan,)).fetchone()
        assert status == 'failed' and guard['state'] == 'manual'
        prior = state['previous_windows'][0] if historical else state
        assert list(prior['attempts']) == [attempt]
        assert prior['attempts'][attempt]['outcome'] == 'started'
    with pytest.raises(psycopg.Error, match='ECOM_PLAN_EXECUTION_UNCERTAIN'):
        control(guarded, (user, project, run, plan), 'resume', guard['epoch'])


def test_active_lease_cannot_issue_after_control_and_sibling_survives(guarded):
    case = seed(guarded, combined=True)
    user, project, run, plan = case
    opt_in(guarded, plan)
    lease = claim(guarded, user, plan)
    assert lease
    with scoped(guarded, user) as db:
        sibling = db.execute("SELECT id FROM ecom_image_plans WHERE project_id=%s AND id<>%s",
                             (project, plan)).fetchone()[0]
    paused = control(guarded, case)
    assert paused['state'] == 'paused'
    assert claim(guarded, user, sibling)
    for sql in ("SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)",
                "SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600,NULL)"):
        with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED|ECOM_PLAN_LEASE_LOST'):
            with scoped(guarded, user) as db:
                db.execute(sql, (plan, lease, uuid4()))
    with scoped(guarded, user) as db:
        assert not db.execute('SELECT renew_detail_page_plan(%s,%s)', (plan, lease)).fetchone()[0]
        assert db.execute("SELECT recovery_state->'attempts' FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone()[0] in (None, {})
    assert not claim(guarded, user, plan)


def test_expired_budget_survives_fresh_sessions_and_clock_changes(guarded):
    user, project, _, plan = failed_case(guarded)
    with psycopg.connect(guarded) as db:
        db.execute("""UPDATE ecom_image_plans SET execution_guard=jsonb_set(
             execution_guard,'{deadline}',to_jsonb(now()-interval '1 second')), updated_at=now()
             WHERE id=%s""", (plan,))
    assert not recover(guarded, user, plan)
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        with scoped(guarded, user) as db:
            db.execute("SELECT resume_detail_page_plan(%s,%s,%s)", (project, plan, uuid4()))


def test_prior_window_model_budget_is_not_refreshed(guarded):
    user, _, run, plan = seed(guarded)
    opt_in(guarded, plan)
    old = [{'counts': {'1': 3}}, {'counts': {'1': 2}}]
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE ecom_image_plans SET recovery_state=%s WHERE id=%s",
                   (Jsonb({'pending_start': True, 'attempts': {}, 'counts': {},
                           'window_task_id': run, 'previous_windows': old}), plan))
    lease = claim(guarded, user, plan)
    assert lease
    with pytest.raises(psycopg.Error, match='ECOM_PLAN_RETRY_EXHAUSTED'):
        with scoped(guarded, user) as db:
            db.execute("SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)", (plan, lease, uuid4()))


def test_old_history_stops_without_truncation_or_reordering(guarded):
    user, _, _, plan = seed(guarded)
    opt_in(guarded, plan)
    with psycopg.connect(guarded) as db:
        db.execute("""UPDATE ecom_image_plans SET
            recovery_state=jsonb_build_object('previous_windows',
                (SELECT jsonb_agg(jsonb_build_object('window_task_id',i) ORDER BY i)
                 FROM generate_series(1,4053) i)),
            stage_attempts=(SELECT jsonb_agg(jsonb_build_object('stage',3,'event',i,'status','failed')
                ORDER BY i) FROM generate_series(1,87831) i)
            WHERE id=%s""", (plan,))
    sql = """SELECT md5(stage_attempts::text),md5(recovery_state::text),
             jsonb_array_length(stage_attempts),jsonb_array_length(recovery_state->'previous_windows')
             FROM ecom_image_plans WHERE id=%s"""
    with scoped(guarded, user) as db:
        before = db.execute(sql, (plan,)).fetchone()
        assert before[2:] == (87831, 4053)
    for _ in range(2):
        assert not claim(guarded, user, plan)
    with scoped(guarded, user) as db:
        assert db.execute(sql, (plan,)).fetchone() == before
        assert db.execute("SELECT execution_guard->>'state' FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone()[0] == 'manual'


def test_reservation_rechecks_real_lease_time_after_transaction_start(guarded):
    user, _, _, plan = seed(guarded)
    opt_in(guarded, plan)
    lease = claim(guarded, user, plan)
    with scoped(guarded, user) as db:
        # A waiter starts before expiry. Put the lease boundary between its
        # transaction snapshot and its next actual attempt at admission.
        with psycopg.connect(guarded) as owner:
            owner.execute("UPDATE ecom_image_plans SET lease_expires_at=clock_timestamp() WHERE id=%s",
                          (plan,))
        assert db.execute("""SELECT now()<lease_expires_at AND clock_timestamp()>lease_expires_at
                              FROM ecom_image_plans WHERE id=%s""", (plan,)).fetchone()[0]
        with pytest.raises(psycopg.Error, match='ECOM_PLAN_LEASE_LOST'):
            db.execute("SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)", (plan, lease, uuid4()))


def test_control_replay_stale_epoch_and_termination_survive_reconnect(guarded):
    case = failed_case(guarded)
    user, project, run, plan = case
    with pytest.raises(psycopg.Error, match='DENIED'):
        control(guarded, (str(uuid4()), project, run, plan))
    with pytest.raises(psycopg.Error, match='DENIED'):
        control(guarded, (user, project, str(uuid4()), plan))
    paused = control(guarded, case)
    request = uuid4()
    resumed = control(guarded, case, 'resume', paused['epoch'], request)
    assert resumed['state'] == 'active'
    assert resumed == control(guarded, case, 'resume', paused['epoch'], request)
    with pytest.raises(psycopg.Error, match='DETAIL_CONTROL_CONFLICT'):
        control(guarded, case, 'terminate', paused['epoch'])
    lease = claim(guarded, user, plan)
    assert lease
    fail_precheck(guarded, user, plan, lease)
    assert not recover(guarded, user, plan)
    with scoped(guarded, user) as db:
        epoch = db.execute("SELECT execution_guard->'epoch' FROM ecom_image_plans WHERE id=%s",
                           (plan,)).fetchone()[0]
    terminated = control(guarded, case, 'terminate', epoch)
    assert terminated['state'] == 'terminated'
    assert resumed == control(guarded, case, 'resume', paused['epoch'], request)
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        control(guarded, case, 'resume', terminated['epoch'])
    with scoped(guarded, user) as db:
        assert db.execute("SELECT count(*) FROM detail_execution_controls WHERE plan_id=%s",
                          (plan,)).fetchone()[0] == 3
        assert db.execute("SELECT execution_guard->>'state' FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone()[0] == 'terminated'


@pytest.mark.parametrize('success', [True, False])
def test_image_pause_preserves_prior_receipt_and_ledger(guarded, success):
    user, project, run, plan, images = ready_item(guarded, 2)
    opt_in(guarded, plan)
    first, second = images
    accept = 'SELECT accept_detail_page_image(%s,%s,%s,%s)'
    args = (project, plan, first['item_id'], Jsonb(first['snapshot']))
    with scoped(guarded, user) as db:
        task = db.execute(accept, args).fetchone()[0]['task_id']
    control(guarded, (user, project, run, plan))
    with scoped(guarded, user) as db:
        replay = db.execute(accept, args).fetchone()[0]
        assert replay['outcome'] == 'replay' and replay['task_id'] == task
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        with scoped(guarded, user) as db:
            db.execute(accept, (project, plan, second['item_id'], Jsonb(second['snapshot'])))
    assert settle(guarded, user, task, success=success)['outcome'] == 'published'
    cost = first['snapshot']['estimated_credits']
    with psycopg.connect(guarded) as db:
        assert db.execute("SELECT count(*) FROM tasks WHERE user_id=%s", (user,)).fetchone()[0] == 1
        assert db.execute("SELECT status,amount FROM credit_transactions WHERE task_id=%s",
                          (task,)).fetchall() == [('confirmed' if success else 'refunded', cost)]
        assert db.execute("SELECT credits FROM users WHERE id=%s",
                          (user,)).fetchone()[0] == (1000 - cost if success else 1000)


def process_reserve(dsn, user, plan, lease):
    try:
        with scoped(dsn, user) as db:
            db.execute("SET LOCAL statement_timeout='15s'")
            return db.execute('SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)',
                              (plan, lease, uuid4())).fetchone()[0]['outcome']
    except psycopg.Error as exc:
        return exc.diag.message_primary


@pytest.mark.parametrize('commit', [True, False], ids=['pause-commits', 'pause-rolls-back'])
def test_waiting_process_observes_pause_transaction_result(guarded, commit):
    user, project, run, plan = seed(guarded)
    opt_in(guarded, plan)
    lease = claim(guarded, user, plan)
    assert lease
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context('spawn')) as pool:
        with scoped(guarded, user) as controlling:
            controlling.execute("SELECT control_detail_execution(%s,%s,%s,'pause',%s,0)",
                                (project, plan, run, uuid4()))
            waiter = pool.submit(process_reserve, guarded, user, plan, lease)
            # Verify real lock contention before releasing the controlling transaction.
            with psycopg.connect(guarded, autocommit=True) as monitor:
                deadline = time.monotonic() + 12
                while not monitor.execute("""
                    SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                        AND %s=ANY(pg_blocking_pids(pid)))
                """, (controlling.info.backend_pid,)).fetchone()[0]:
                    assert not waiter.done(), waiter.result()
                    assert time.monotonic() < deadline, 'No PostgreSQL lock wait observed'
                    time.sleep(.025)
            if not commit:
                controlling.rollback()
        assert waiter.result(timeout=15) == ('DETAIL_EXECUTION_BLOCKED' if commit else 'execute')
    with scoped(guarded, user) as db:
        state, guard = db.execute("SELECT recovery_state,execution_guard FROM ecom_image_plans WHERE id=%s",
                                  (plan,)).fetchone()
        assert len(state.get('attempts', {})) == (0 if commit else 1)
        assert guard.get('state', 'active') == ('paused' if commit else 'active')


def aggregate(dsn, case):
    from types import SimpleNamespace
    from core.local_db import LocalDBClient
    from services.detail_page_generation import DetailPageWorker

    user, project, run, _ = case
    raw = LocalDBClient(psycopg.conninfo.make_conninfo(dsn, user='everydayai'), min_size=1, max_size=2)
    try:
        service = SimpleNamespace(user_id=user, org_id=None, db=raw)
        DetailPageWorker.aggregate(service, {'id': project, 'run_state': {'run_id': run}}, [])
    finally:
        raw.pool.close()


def test_paused_planning_receipt_saves_exactly_one_total_charge(guarded):
    case = seed(guarded)
    user, _, _, plan = case
    opt_in(guarded, plan)
    lease = claim(guarded, user, plan)
    for stage, cost in [(1, 2), (2, 3), (3, 5)]:
        attempt = uuid4()
        with scoped(guarded, user) as db:
            receipt = db.execute('SELECT reserve_ecom_plan_attempt(%s,%s,%s,%s,600)',
                                 (plan, lease, attempt, stage)).fetchone()[0]
            assert receipt['outcome'] == 'execute'
        if stage == 3:
            control(guarded, case)
            aggregate(guarded, case)
            with scoped(guarded, user) as db:
                assert db.execute('SELECT renew_detail_page_plan(%s,%s)', (plan, lease)).fetchone()[0]
        for outcome in ('saved', 'replay'):
            with scoped(guarded, user) as db:
                result = db.execute("""
                    SELECT finish_ecom_plan_attempt(%s,%s,%s,%s,%s,'completed',%s,%s,NULL,NULL,%s)
                """, (plan, lease, stage, attempt, Jsonb({'user_credits': cost}), Jsonb({'stage': stage}),
                      'ready' if stage == 3 else 'planning', cost)).fetchone()[0]
                assert result['outcome'] == outcome
        with scoped(guarded, user) as db:
            assert db.execute('SELECT credits FROM users WHERE id=%s',
                              (user,)).fetchone()[0] == (990 if stage == 3 else 1000)
    with psycopg.connect(guarded) as db:
        assert db.execute('SELECT change_amount FROM credits_history WHERE user_id=%s',
                          (user,)).fetchall() == [(-10,)]
        assert db.execute("SELECT status,execution_guard->>'state' FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone() == ('ready', 'paused')


def test_position_draft_completes_with_prior_receipt_during_pause(guarded):
    from tests.test_ecommerce_format_recovery_postgres import complete
    from tests.test_ecommerce_position_postgres import start, reserve, save_position

    user, project, plan, lease, draft = start(guarded, count=1)
    with scoped(guarded, user) as db:
        run = db.execute('SELECT generation_run_id FROM ecom_image_plans WHERE id=%s', (plan,)).fetchone()[0]
        attempt, receipt = reserve(db, plan, lease)
        assert receipt['outcome'] == 'execute'
    control(guarded, (user, project, run, plan))
    with scoped(guarded, user) as db:
        draft, _, result = save_position(db, plan, lease, draft, attempt, credits=7)
        assert result['outcome'] == 'saved'
    for expected in ('saved', 'replay'):
        with scoped(guarded, user) as db:
            assert complete(db, plan, lease, draft)['outcome'] == expected
    with psycopg.connect(guarded) as db:
        assert db.execute('SELECT change_amount FROM credits_history WHERE user_id=%s',
                          (user,)).fetchall() == [(-7,)]
        assert db.execute("""SELECT status,execution_guard->>'state',
            stage_drafts#>>'{3,local_completion,provider_calls}' FROM ecom_image_plans WHERE id=%s
        """, (plan,)).fetchone() == ('ready', 'paused', '0')


def test_rollbacks_cannot_remove_in_use_dispatch_fences(guarded):
    case = seed(guarded)
    user, _, _, plan = case
    control(guarded, case)
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_ROLLBACK_UNSAFE'):
        with psycopg.connect(guarded) as db:
            for migration in ('404_detail_runtime_summary', '403_detail_execution_guard'):
                db.execute((MIGRATIONS / 'rollback' / f'{migration}_rollback.sql').read_text())
    assert not claim(guarded, user, plan)
    with scoped(guarded, user) as db:
        assert db.execute('SELECT count(*) FROM detail_execution_controls WHERE plan_id=%s',
                          (plan,)).fetchone()[0] == 1


@pytest.mark.parametrize('kind', ['stages', 'windows'])
def test_stable_history_cursor_during_append_and_owner_check(guarded, kind):
    user, project, _, plan = seed(guarded)
    before = [{'stage': 3, 'status': 'failed', 'error': {'code': 'ANALYSIS_MEDIA_TIMEOUT'},
               'internal': 'private-payload', 'attempts': {str(i): {'provider': 'private-payload'}}}
              for i in range(7)]
    query = 'SELECT read_detail_plan_history(%s,%s,%s,%s,3)'

    def append(data):
        with psycopg.connect(guarded) as db:
            db.execute("UPDATE ecom_image_plans SET stage_attempts=%s,recovery_state=%s WHERE id=%s",
                       (Jsonb(data), Jsonb({'previous_windows': data}), plan))

    append(before)
    with pytest.raises(psycopg.Error, match='DENIED'):
        with scoped(guarded, str(uuid4())) as db:
            db.execute(query, (project, plan, kind, None))
    cursor = None
    for index, expected in enumerate(([7, 6, 5], [4, 3, 2], [1])):
        with scoped(guarded, user) as db:
            page = db.execute(query, (project, plan, kind, cursor)).fetchone()[0]
        assert [item['ordinal'] for item in page['items']] == expected
        assert 'private-payload' not in str(page)
        if index == 0:
            assert page['total'] == 7
            append(before + [before[-1]])
        cursor = page['next_before']
    assert cursor is None


def test_same_source_cannot_reopen_a_blocked_job(guarded):
    user, _, _, plan = failed_case(guarded)
    source = 'initial:1:1'
    first = job_claim(guarded, user, plan, 'plan', source, blocked=True)
    assert first['outcome'] == 'blocked'
    assert job_claim(guarded, user, plan, 'plan', source)['outcome'] == 'blocked'
    with scoped(guarded, user) as db:
        assert db.execute("""SELECT status,delivery_recovery#>>'{plan,status}',lease_token
            FROM ecom_image_plans WHERE id=%s""", (plan,)).fetchone() == ('failed', 'blocked', None)


def test_claim_race_grants_only_one_worker(guarded):
    user, _, _, plan = seed(guarded)
    opt_in(guarded, plan)
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context('spawn')) as pool:
        with scoped(guarded, user) as gate:
            gate.execute("SELECT id FROM detail_projects WHERE user_id=%s FOR UPDATE", (user,))
            workers = [pool.submit(claim, guarded, user, plan) for _ in range(2)]
            with psycopg.connect(guarded, autocommit=True) as monitor:
                deadline = time.monotonic() + 12
                while monitor.execute("""
                    SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                        AND wait_event_type='Lock' AND query LIKE 'SELECT claim_ecom_image_plan%%'
                """).fetchone()[0] != 2:
                    assert not any(w.done() for w in workers)
                    assert time.monotonic() < deadline, 'Two blocked claimants never arrived'
                    time.sleep(.025)
        leases = [worker.result(timeout=15) for worker in workers]
    assert len([token for token in leases if token]) == 1
    with scoped(guarded, user) as db:
        assert db.execute("SELECT lease_token::text FROM ecom_image_plans WHERE id=%s",
                          (plan,)).fetchone()[0] in leases


@pytest.mark.parametrize('archived', [False, True])
def test_local_timeout_closure_is_not_provider_confirmation(guarded, archived):
    from services.detail_page_generation import can_resume_plan

    user, _, _, plan = failed_case(guarded)
    timeout = {'outcome': 'uncertain', 'completed_at': '2026-12-29T01:02:03Z',
               'usage': {'error_type': 'ModelGatewayTimeoutError', 'error_code': 'MODEL_TIMEOUT',
                         'local_request_closed': True}}
    state = {'attempts': {str(uuid4()): timeout}}
    if archived:
        state = {'attempts': {}, 'previous_windows': [state]}
    with psycopg.connect(guarded) as db:
        projection = db.execute("""UPDATE ecom_image_plans SET recovery_state=%s
                WHERE id=%s RETURNING detail_runtime_summary""", (Jsonb(state), plan)).fetchone()[0]
    assert not can_resume_plan({'status': 'failed', 'recovery_state': projection})
    assert not recover(guarded, user, plan)


def test_completed_stage_preserves_the_next_stage_after_two_preflight_failures(guarded):
    user, _, _, plan = failed_case(guarded)
    assert recover(guarded, user, plan)
    fail_precheck(guarded, user, plan, claim(guarded, user, plan))
    assert recover(guarded, user, plan)
    lease = claim(guarded, user, plan)
    assert lease
    attempt = uuid4()
    with scoped(guarded, user) as db:
        assert db.execute("SELECT reserve_ecom_plan_attempt(%s,%s,%s,1,600)",
                          (plan, lease, attempt)).fetchone()[0]['outcome'] == 'execute'
        db.execute("""SELECT finish_ecom_plan_attempt(%s,%s,1,%s,'{}','completed',
                   '{"facts":"persisted"}','planning',NULL,NULL,0)""", (plan, lease, attempt))
    with scoped(guarded, user) as db:
        db.execute("SELECT fail_ecom_plan(%s,%s,2,'failed',%s)",
                   (plan, lease, Jsonb({'code': 'ANALYSIS_MEDIA_TIMEOUT'})))
    assert recover(guarded, user, plan)
    assert claim(guarded, user, plan)
    with scoped(guarded, user) as db:
        assert db.execute("""SELECT current_stage, stage_outputs#>>'{1,facts}',
            jsonb_array_length(recovery_state->'previous_windows')
            FROM ecom_image_plans WHERE id=%s""", (plan,)).fetchone() == (2, 'persisted', 3)
