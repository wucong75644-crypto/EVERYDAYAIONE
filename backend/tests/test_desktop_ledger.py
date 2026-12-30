"""Socket-only cluster; exercise actual migrations, accounts, RLS and cleanup."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import getpass
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool
import pytest

from services.desktop_inference import InferenceError, Principal
from services.desktop_ledger import DesktopLedger

SQL = Path(__file__).parents[1] / 'migrations'
UP = (SQL / '398_desktop_inference.sql').read_text()
DOWN = (SQL / 'rollback/398_desktop_inference_rollback.sql').read_text()
ROUTE = '/api/v1/chat/completions'


@pytest.fixture(scope='module')
def pool(chat_image_postgres_socket):
    dsn = make_conninfo(host=chat_image_postgres_socket, dbname='postgres', user=getpass.getuser())
    with psycopg.connect(dsn) as c:
        c.execute('CREATE ROLE everydayai_owner; CREATE ROLE everydayai; GRANT CREATE ON SCHEMA public TO everydayai, everydayai_owner; SET LOCAL ROLE everydayai')
        schema = (Path(__file__).parent/'fixtures/chat_image_lifecycle_schema.sql').read_text()
        c.execute(schema[schema.index('CREATE TABLE users'):schema.index('CREATE TABLE change_sets')])
        c.execute("ALTER TABLE credits_history ADD COLUMN related_id uuid")
        c.execute("ALTER TYPE credits_change_type ADD VALUE 'conversation_cost'")
        c.execute("ALTER TYPE credits_change_type ADD VALUE 'image_generation_cost'")
        c.execute("ALTER TYPE credits_change_type ADD VALUE 'video_generation_cost'")
        c.execute((SQL/'040_atomic_refund_credits.sql').read_text())
        c.execute(UP)
        c.execute(DOWN)
        c.execute(UP)
        c.execute(UP)

        video = (SQL/'402_desktop_video.sql').read_text()
        c.execute(video)
        c.execute((SQL/'rollback/402_desktop_video_rollback.sql').read_text())
        c.execute(video)
        c.execute(video)

        queue = (SQL/'411_desktop_image_queue.sql').read_text()
        c.execute(queue)
        c.execute((SQL/'rollback/411_desktop_image_queue_rollback.sql').read_text())
        c.execute(queue)
        c.execute(queue)

    def role(conn):
        conn.execute('SET ROLE everydayai')

    with ConnectionPool(dsn, min_size=2, max_size=10, kwargs={'autocommit': True},
                        configure=role) as connections:
        yield connections


@pytest.fixture
def subject(pool):
    actor = Principal(*(str(uuid4()) for _ in range(3)))
    with pool.connection() as c:
        c.execute('INSERT INTO users(id,credits) VALUES(%s,100)', (actor.user_id,))
        c.execute('INSERT INTO organizations(id) VALUES(%s)', (actor.org_id,))
        c.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (actor.org_id,actor.user_id))
    return DesktopLedger(pool, price_version='test'), actor


def reserve(ledger, a, digest='b', maximum=8):
    ledger.reserve(a, ROUTE, 'a'*64, digest*64, 'xl-chat', 'mock', maximum, None)


def balance(pool, a):
    with pool.connection() as c:
        return c.execute('SELECT credits FROM users WHERE id=%s', (a.user_id,)).fetchone()[0]


def test_competing_reservations_restart_and_history(pool, subject):
    ledger, actor = subject

    def race(_):
        p = Principal(actor.org_id,actor.user_id,str(uuid4()))
        try:
            reserve(ledger, p)
            return p
        except InferenceError as exc:
            assert exc.code == 'request_in_progress'
            return exc.request_id

    with ThreadPoolExecutor(8) as workers:
        outcomes = list(workers.map(race, range(12)))
    winner, = [r for r in outcomes if isinstance(r, Principal)]
    assert outcomes.count(winner.request_id) == 11
    assert balance(pool, actor) == 92
    with pytest.raises(InferenceError, match='核对') as failure:
        reserve(ledger, actor, 'c')
    assert failure.value.code == 'idempotency_conflict'
    ledger.dispatch(winner)
    ledger.uncertain(winner)
    with pool.connection() as c:
        assert c.execute('SELECT cleanup_expired_credit_locks()').fetchone() == (0,)
        assert c.execute('SELECT count(*) FROM desktop_inference').fetchone() == (0,)
    restored = DesktopLedger(pool, price_version='test')
    with ThreadPoolExecutor(6) as workers:
        assert sum(workers.map(lambda _: restored.finish(winner, 3, {'total_tokens': 19}), range(8))) == 1
    assert not ledger.failed(winner)
    assert balance(pool, actor) == 97
    with pytest.raises(InferenceError) as conflict:
        reserve(ledger, actor)
    assert conflict.value.code == 'request_already_completed'
    now = datetime.now(timezone.utc)
    rows = restored.usage(actor, now-timedelta(days=1), now)
    assert len(rows) == 1 and rows[0]['credits'] == 3 and rows[0]['tokens'] == 19
    with pool.connection() as c:
        assert c.execute('SELECT change_amount,balance_after FROM credits_history WHERE related_id=%s',
                         (winner.request_id,)).fetchall() == [(-3,97)]
        c.execute("UPDATE org_members SET role='member' WHERE user_id=%s", (actor.user_id,))
        with pytest.raises(psycopg.errors.RaiseException), c.transaction():
            c.execute(DOWN)
    with pytest.raises(InferenceError):
        restored.usage(actor, now-timedelta(days=1), now)


def test_insufficient_and_failure_rollback(pool, subject):
    ledger, actor = subject
    with pytest.raises(InferenceError) as poor:
        reserve(ledger, actor, maximum=101)
    assert poor.value.status == 402
    reserve(ledger, actor)
    ledger.dispatch(actor)
    with pool.connection() as c:
        c.execute('ALTER TABLE credits_history ADD CONSTRAINT fail_test CHECK (change_amount<>-4)')
        try:
            with pytest.raises(psycopg.errors.CheckViolation):
                ledger.finish(actor, 4, {})
        finally:
            c.execute('ALTER TABLE credits_history DROP CONSTRAINT fail_test')
    assert balance(pool, actor) == 92
    assert ledger.failed(actor) and not ledger.failed(actor)
    assert balance(pool, actor) == 100


def test_disabled_after_hold_and_wrong_owner(pool, subject):
    ledger, actor = subject
    reserve(ledger, actor)
    with pytest.raises(InferenceError):
        ledger.failed(Principal(str(uuid4()), actor.user_id, actor.request_id))
    with pool.connection() as c:
        c.execute("UPDATE users SET status='disabled' WHERE id=%s", (actor.user_id,))
    with pytest.raises(InferenceError):
        ledger.dispatch(actor)
    assert balance(pool, actor) == 100


async def test_receipt_recovery_without_new_work(pool, subject):
    from services.desktop_recovery import DesktopRecovery
    from unittest.mock import AsyncMock

    ledger, a = subject
    images = AsyncMock()
    worker = DesktopRecovery(ledger, images)
    provider = str(uuid4())
    ledger.reserve(a, '/api/v1/images/edits', 'e'*64, 'f'*64, 'test', 'image', 6, None)
    ledger.dispatch(a)
    ledger.accepted(a, provider)
    ledger.uncertain(a)
    assert not await worker.notification('not-associated')
    images.reconcile.assert_not_called()

    async def done(op, original, model, maximum):
        assert (original, model, maximum) == (provider, 'image', 6)
        await op.finish(maximum, {'images': 1})
        return True

    images.reconcile.side_effect = done
    with pool.connection() as conn:
        conn.execute("SET app.access_kind = 'worker'")
        try:
            conn.execute("UPDATE desktop_inference SET updated_at=now()-interval '1 hour'")
        finally:
            conn.execute('RESET app.access_kind')
    import asyncio
    await asyncio.gather(worker.sweep(60), worker.notification(provider))
    assert not await worker.notification(provider)
    assert balance(pool,a) == 94
    assert ledger.status(a,a.request_id)['actual'] == 6
    with pytest.raises(InferenceError):
        ledger.status(a,uuid4())


def test_image_result_scoped_and_read_only(pool, subject):
    ledger, actor = subject
    ledger.reserve(actor, '/api/v1/images/edits', 'a'*64, 'e'*64, 'alias', 'model', 6, None)
    ledger.dispatch(actor)
    provider = str(uuid4())
    ledger.accepted(actor, provider)
    ledger.finish(actor, 6, {'images': 1})
    assert ledger.image_result(actor, actor.request_id)['provider_id'] == provider
    colleague = Principal(actor.org_id, str(uuid4()), str(uuid4()))
    with pool.connection() as c:
        c.execute('INSERT INTO users(id,credits) VALUES(%s,50)', (colleague.user_id,))
        c.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (actor.org_id,colleague.user_id))
    reserve(ledger, colleague)
    for key in (actor.request_id, colleague.request_id):
        with pytest.raises(InferenceError) as error:
            ledger.image_result(colleague, key)
        assert error.value.status == 404
    ledger.failed(colleague)
    assert balance(pool,actor) == 94
