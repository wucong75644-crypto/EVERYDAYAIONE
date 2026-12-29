"""Concurrent row locks and transaction-bound rollback on a socket-only cluster."""
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from tests import test_desktop_admission as fixtures

cluster = fixtures.cluster


@pytest.fixture
def mapped(cluster):
    org, user = uuid4(), uuid4()
    staff = str(uuid4())
    with psycopg.connect(**cluster) as conn:
        conn.execute("INSERT INTO organizations VALUES (%s,'corp','active',5)", (org,))
        conn.execute("INSERT INTO users(id,status) VALUES (%s,'active')", (user,))
        conn.execute("INSERT INTO org_members VALUES (%s,%s,'member','active')", (org, user))
        conn.execute("""INSERT INTO wecom_user_mappings(org_id,user_id,corp_id,wecom_userid)
            VALUES (%s,%s,'corp',%s)""", (org, user, staff))
        conn.execute("""INSERT INTO desktop_attempts(attempt_hash,org_id,expires_at)
            VALUES (%s,%s,now()+interval '2 minutes')""", (staff.replace('-', '')*2, org))

    def admit():
        with psycopg.connect(**cluster) as c:
            c.execute('SET LOCAL ROLE everydayai')
            c.execute("SET LOCAL app.access_kind='authorization'")
            c.execute("SELECT set_config('app.org_id',%s,true)", (str(org),))
            return c.execute("SELECT desktop_admit_wecom(%s,'corp',%s,%s)",
                             (org, staff, staff.replace('-', '')*2)).fetchone()[0]
    return org, user, staff, admit


def _blocked(conn, pending):
    deadline = time.monotonic() + 2
    while not conn.execute("""SELECT EXISTS(SELECT 1 FROM pg_locks
                              WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]:
        assert not pending.done() and time.monotonic() < deadline, 'expected organization lock wait'
        time.sleep(0.01)


@pytest.mark.parametrize('change', ['remove_mapping', 'disable_org'])
def test_classification_is_not_authorization(cluster, mapped, change):
    org, user, staff, admit = mapped
    with psycopg.connect(**cluster, autocommit=True) as conn, ThreadPoolExecutor(1) as worker:
        # Even a valid unconsumed approval must not allow creation under SHARE.
        conn.execute("""INSERT INTO desktop_wecom_admissions VALUES
                        (%s,'corp',%s,'valid',now(),now(),NULL,NULL)""", (org, staff))
        with conn.transaction():
            conn.execute('SELECT id FROM organizations WHERE id=%s FOR UPDATE', (org,))
            pending = worker.submit(admit)
            _blocked(conn, pending)
            if change == 'remove_mapping':
                conn.execute('DELETE FROM wecom_user_mappings WHERE user_id=%s', (user,))
            else:
                conn.execute("UPDATE organizations SET status='suspended' WHERE id=%s", (org,))
        assert pending.result(timeout=4) is None
        assert conn.execute('SELECT consumed_by FROM desktop_wecom_admissions WHERE org_id=%s',
                            (org,)).fetchone() == (None,)
        assert conn.execute('SELECT user_id FROM org_members WHERE org_id=%s', (org,)).fetchall() == [(user,)]
        assert conn.execute('SELECT count(*) FROM credits_history WHERE org_id=%s', (org,)).fetchone() == (0,)


def test_lock_migration_and_rollback(cluster, mapped):
    org, user, _, admit = mapped
    with psycopg.connect(**cluster, autocommit=True) as conn, ThreadPoolExecutor(1) as worker:
        def definition():
            return conn.execute("""SELECT prosrc,proowner,proacl,proconfig
                FROM pg_proc WHERE oid='public.desktop_admit_wecom(uuid,text,text,text)'::regprocedure""").fetchone()

        original = definition()
        with conn.transaction():
            conn.execute(fixtures.LOCK_ROLLBACK.read_text())
        previous = definition()
        assert previous[0] in fixtures.MIGRATION.read_text() and previous[1:] == original[1:]
        # 399 waits on this lock, 401 must not. Release before the 3s timeout.
        with conn.transaction():
            conn.execute("SELECT id FROM organizations WHERE id=%s FOR KEY SHARE", (org,))
            pending = worker.submit(admit)
            _blocked(conn, pending)
        assert pending.result(timeout=4) == user
        with conn.transaction():
            conn.execute(fixtures.LOCK_CHANGE.read_text())
            conn.execute(fixtures.LOCK_CHANGE.read_text())
        assert definition() == original
        with conn.transaction():
            conn.execute("SELECT id FROM organizations WHERE id=%s FOR KEY SHARE", (org,))
            assert worker.submit(admit).result(timeout=2) == user


@pytest.mark.parametrize('script', [fixtures.LOCK_CHANGE, fixtures.LOCK_ROLLBACK])
def test_missing_admission_role_contract_is_not_recreated(cluster, script):
    with psycopg.connect(**cluster) as conn, conn.transaction(force_rollback=True):
        conn.execute((fixtures.SQL / 'rollback/399_desktop_admission_rollback.sql').read_text())
        with pytest.raises(psycopg.errors.RaiseException, match='not installed'), conn.transaction():
            conn.execute(script.read_text())
        assert conn.execute("""SELECT to_regprocedure(
            'public.desktop_admit_wecom(uuid,text,text,text)')""").fetchone() == (None,)
