"""Real SQL budget, actor, control and downgrade contracts. Unix-socket fixture only."""
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_ecommerce_recovery_postgres import ecom_db
from tests.test_detail_page_generation_postgres import page_db, scoped, seed
from tests.test_detail_page_delivery_recovery import delivery_db, opt_in, due, job_claim
from tests.test_ecommerce_format_recovery_postgres import format_db
from tests.test_ecommerce_position_postgres import positions_db, start, save_position, reserve, complete

SQL = Path(__file__).parents[1] / 'migrations'
UP = (SQL / '403_detail_execution_guard.sql').read_text()
DOWN = (SQL / 'rollback/403_detail_execution_guard_rollback.sql').read_text()


@pytest.fixture(scope='module')
def guarded(positions_db):
    with psycopg.connect(positions_db) as db:
        db.execute((SQL / '289_detail_generation_history.sql').read_text())
        db.execute(UP)
        db.execute(DOWN)
        db.execute(UP)
    return positions_db


def control(dsn, ids, action, epoch, request=None):
    user, project, run, plan = ids
    with scoped(dsn, user) as db:
        return db.execute('SELECT control_detail_execution(%s,%s,%s,%s,%s,%s)',
                          (project, plan, run, action, request or uuid4(), epoch)).fetchone()[0]


def claim(dsn, user, plan):
    token = str(uuid4())
    with scoped(dsn, user) as db:
        result = db.execute('SELECT claim_ecom_image_plan(%s,NULL,%s,600)', (plan, token)).fetchone()[0]
        assert 'stage_attempts' not in result
        return token if result['claimed'] else None


def test_controls_idempotent_scoped_and_cannot_downgrade(guarded):
    ids = seed(guarded)
    user, project, run, plan = ids
    request = uuid4()
    paused = control(guarded, ids, 'pause', 0, request)
    assert paused['state'] == 'paused' and paused['epoch'] == 1
    with pytest.raises(psycopg.Error, match='DETAIL_CONTROL_CONFLICT'):
        control(guarded, ids, 'terminate', 0, request)
    for field in range(4):
        foreign = list(ids)
        foreign[field] = str(uuid4())
        with pytest.raises(psycopg.Error, match='DENIED'):
            control(guarded, foreign, 'resume', 1)
    assert control(guarded, ids, 'resume', 1)['state'] == 'active'
    assert control(guarded, ids, 'pause', 0, request) == paused
    with scoped(guarded, user) as db:
        assert db.execute('SELECT COUNT(*) FROM detail_execution_controls WHERE plan_id=%s', (plan,)).fetchone()[0] == 2
    assert control(guarded, ids, 'terminate', 2)['state'] == 'terminated'
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        control(guarded, ids, 'resume', 3)
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_ROLLBACK_UNSAFE'):
        with psycopg.connect(guarded) as db:
            db.execute(DOWN)


def test_fifth_claim_is_honored_once_then_manual_grant_is_single_use(guarded):
    ids = seed(guarded)
    user, project, run, plan = ids
    opt_in(guarded, plan)
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE ecom_image_plans SET status='failed',delivery_recovery=%s WHERE id=%s",
                   (Jsonb({'plan': {'attempts': 4}}), plan))
    assert job_claim(guarded, user, plan, 'plan', 'initial:0:1')['outcome'] == 'waiting'
    due(guarded, plan, 'plan')
    job = job_claim(guarded, user, plan, 'plan', 'initial:0:1')
    assert job['attempts'] == 5
    with scoped(guarded, user) as db:
        db.execute('SELECT resume_detail_delivery_plan(%s,%s)', (plan, job['claim_token']))
    assert claim(guarded, user, plan)
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE ecom_image_plans SET lease_expires_at=NOW()-interval '1 second' WHERE id=%s", (plan,))
    assert not claim(guarded, user, plan)
    request = uuid4()
    result = control(guarded, ids, 'resume', 1, request)
    assert result['manual_count'] == 1
    assert claim(guarded, user, plan)
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE ecom_image_plans SET lease_expires_at=NOW()-interval '1 second' WHERE id=%s", (plan,))
    assert control(guarded, ids, 'resume', 1, request) == result
    assert not claim(guarded, user, plan)


def test_paused_position_receipt_and_original_credit_arithmetic(guarded):
    user, project, plan, lease, draft = start(guarded, count=1)
    with scoped(guarded, user) as db:
        run = db.execute("SELECT generation_run_id FROM ecom_image_plans WHERE id=%s", (plan,)).fetchone()[0]
        attempt, _ = reserve(db, plan, lease)
    ids = (user, project, run, plan)
    control(guarded, ids, 'pause', 0)
    with pytest.raises(psycopg.Error, match='ECOM_PLAN_EXECUTION_UNCERTAIN'):
        control(guarded, ids, 'resume', 1)
    with scoped(guarded, user) as db:
        draft, _, receipt = save_position(db, plan, lease, draft, attempt, credits=7)
        assert receipt['outcome'] == 'saved'
        assert complete(db, plan, lease, draft)['outcome'] == 'saved'
        assert complete(db, plan, lease, draft)['outcome'] == 'replay'
        assert db.execute('SELECT credits FROM users WHERE id=%s', (user,)).fetchone()[0] == 993


def test_crash_after_delivery_claim_does_not_reset_deadline_or_stagnation(guarded):
    user, project, run, plan = seed(guarded)
    opt_in(guarded, plan)
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE ecom_image_plans SET status='failed' WHERE id=%s", (plan,))
    first = job_claim(guarded, user, plan, 'plan', 'initial:0:1')
    for n in range(3):
        due(guarded, plan, 'plan', expired=bool(n))
        job = job_claim(guarded, user, plan, 'plan', 'initial:0:1')
        assert job['outcome'] == 'execute' and job['stagnant'] == n+1
        assert job['deadline'] == first['deadline'] and job['request_id'] == first['request_id']
    due(guarded, plan, 'plan', expired=True)
    blocked = job_claim(guarded, user, plan, 'plan', 'initial:0:1')
    assert blocked['outcome'] == 'blocked' and blocked['reason'] == 'DETAIL_NO_PROGRESS'
    assert job_claim(guarded, user, plan, 'plan', 'initial:0:1')['outcome'] == 'blocked'
    resumed = control(guarded, (user, project, run, plan), 'resume', 1)
    assert resumed['state'] == 'active'
    assert claim(guarded, user, plan)


@pytest.mark.parametrize('uncertain', [False, True])
def test_explicit_new_run_after_termination_requires_closed_work(guarded, uncertain):
    ids = seed(guarded)
    user, project, run, plan = ids
    control(guarded, ids, 'terminate', 0)
    with psycopg.connect(guarded) as db:
        db.execute("UPDATE detail_projects SET status='failed' WHERE id=%s", (project,))
        if uncertain:
            db.execute("UPDATE ecom_image_plans SET recovery_state=%s WHERE id=%s",
                       (Jsonb({'previous_windows': [{'attempts': {'old': {'outcome': 'uncertain'}}}]}), plan))
    new_run = str(uuid4())
    with scoped(guarded, user) as db:
        rows = db.execute('SELECT to_jsonb(p) FROM ecom_image_plans p WHERE id=%s', (plan,)).fetchone()[0]
        rows.update(id=str(uuid4()), generation_run_id=new_run)
        args = (project, new_run, Jsonb([rows]))
        sql = 'SELECT start_detail_page_run(%s,2,%s,%s)'
        if uncertain:
            with pytest.raises(psycopg.Error, match='ECOM_PLAN_EXECUTION_UNCERTAIN'):
                db.execute(sql, args)
        else:
            assert db.execute(sql, args).fetchone()[0]['run_state']['run_id'] == new_run
            assert db.execute("SELECT execution_guard->>'state' FROM ecom_image_plans WHERE id=%s",
                              (plan,)).fetchone()[0] == 'terminated'


def test_ready_verification_is_a_single_bounded_lease(guarded):
    from concurrent.futures import ThreadPoolExecutor
    from tests.test_detail_page_generation_postgres import ready_item
    user, project, run, plan, entries = ready_item(guarded, 2)
    ids = (user, project, run, plan)

    def reserve_token(token, epoch=0):
        with scoped(guarded, user) as db:
            return db.execute('SELECT claim_detail_acceptance(%s,%s,%s)',
                              (plan, token, epoch)).fetchone()[0]['outcome']

    def submit(token):
        with scoped(guarded, user) as db:
            return db.execute("SELECT accept_claimed_detail_group(%s,%s,%s,NULL,%s)",
                              (project, plan, Jsonb(entries), token)).fetchone()[0]

    tokens = [uuid4() for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(reserve_token, tokens))
    assert outcomes.count('execute') == 1 and outcomes.count('waiting') == 3
    winner = tokens[outcomes.index('execute')]
    for count in range(3):
        with psycopg.connect(guarded) as db:
            db.execute("""UPDATE ecom_image_plans SET acceptance_guard=jsonb_set(acceptance_guard,
                '{lease_expires_at}',to_jsonb(now()-interval '1 second')) WHERE id=%s""", (plan,))
        with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
            submit(winner)
        winner = uuid4()
        assert reserve_token(winner) == ('execute' if count < 2 else 'blocked')
    with scoped(guarded, user) as db:
        assert db.execute('SELECT count(*) FROM tasks WHERE user_id=%s', (user,)).fetchone()[0] == 0
    control(guarded, ids, 'resume', 1)
    new = uuid4()
    assert reserve_token(new, 2) == 'execute'
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        submit(winner)
    assert len(submit(new)) == 2
    assert reserve_token(uuid4(), 2) == 'replay'


def test_resume_fences_late_reference_validation_error(guarded):
    from tests.test_detail_page_generation_postgres import ready_item
    user, project, run, plan, entries = ready_item(guarded, 1)
    token = uuid4()
    with scoped(guarded, user) as db:
        assert db.execute('SELECT claim_detail_acceptance(%s,%s,0)', (plan, token)).fetchone()[0]['outcome'] == 'execute'
        db.execute('SELECT resume_detail_page_plan(%s,%s,%s)', (project, plan, uuid4()))
        assert not db.execute("SELECT finish_detail_acceptance_error(%s,%s,%s)",
                              (plan, token, Jsonb({'code':'TEST','attempt_id':str(uuid4())}))).fetchone()[0]
    with pytest.raises(psycopg.Error, match='DETAIL_EXECUTION_BLOCKED'):
        with scoped(guarded, user) as db:
            db.execute('SELECT accept_claimed_detail_group(%s,%s,%s,NULL,%s)',
                       (project, plan, Jsonb(entries), token))
