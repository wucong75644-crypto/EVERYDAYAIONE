"""Exercise 116 + 399 with an empty socket-only database; never use configured URLs."""
import getpass
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

SQL = Path(__file__).parents[1] / 'migrations'
MIGRATION = SQL / '399_desktop_admission.sql'
LOCK_CHANGE = SQL / '401_desktop_admission_lock.sql'
LOCK_ROLLBACK = SQL / 'rollback/401_desktop_admission_lock_rollback.sql'


@pytest.fixture(scope='module')
def cluster(chat_image_postgres_socket):
    options = dict(host=chat_image_postgres_socket, dbname='postgres', user=getpass.getuser())
    with psycopg.connect(**options) as db:
        db.execute("""
            CREATE ROLE everydayai_owner; CREATE ROLE everydayai;
            GRANT CREATE ON SCHEMA public TO everydayai, everydayai_owner;
            SET LOCAL ROLE everydayai;
            CREATE TYPE user_created_by AS ENUM ('wecom');
            CREATE TYPE user_role AS ENUM ('user');
            CREATE TYPE account_status AS ENUM ('active', 'disabled');
            CREATE TYPE credits_change_type AS ENUM ('register_gift');
            CREATE TABLE users(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), nickname text,
                login_methods jsonb, created_by user_created_by, role user_role, credits int,
                status account_status, last_login_at timestamptz);
            CREATE TABLE organizations(id uuid PRIMARY KEY, wecom_corp_id text, status text, max_members int);
            CREATE TABLE org_members(org_id uuid, user_id uuid, role text, status text, PRIMARY KEY(org_id,user_id));
            CREATE TABLE credits_history(user_id uuid, change_amount int, balance_after int,
                change_type credits_change_type, description text, org_id uuid);
        """)
        db.execute((SQL / '026_add_wecom_user_mappings.sql').read_text())
        db.execute('ALTER TABLE wecom_user_mappings ADD COLUMN org_id uuid')
        db.execute((SQL / '116_wecom_dedup_root_fix.sql').read_text())
        db.execute(MIGRATION.read_text())
        db.execute((SQL / '400_desktop_sessions.sql').read_text())
        db.execute(LOCK_CHANGE.read_text())
    return options


def test_admission_and_rollback(cluster):
    org = uuid4()
    def call(conn):
        conn.execute("SET LOCAL app.access_kind = 'authorization'")
        conn.execute("SELECT set_config('app.org_id',%s,true)", (str(org),))
        return conn.execute("SELECT desktop_admit_wecom(%s,'corp','employee',repeat('a',64))", (org,)).fetchone()[0]

    with psycopg.connect(**cluster) as db:
        db.execute("INSERT INTO organizations VALUES (%s,'corp','active',10)", (org,))
        assert call(db) is None
        db.execute("""INSERT INTO desktop_wecom_admissions
            VALUES (%s,'corp','employee','approval',now(),now(),now(),NULL)""", (org,))
        assert call(db) is None
        db.execute("UPDATE desktop_wecom_admissions SET removed_at=NULL")
        assert call(db) is None
        db.execute("INSERT INTO desktop_attempts VALUES(repeat('a',64),%s,now()+interval '1 minute',now())", (org,))
        assert call(db) is None
        db.execute("UPDATE desktop_attempts SET terminal_at=NULL, expires_at=now()-interval '1 second'")
        assert call(db) is None
        db.execute("UPDATE desktop_attempts SET expires_at=now()+interval '1 minute'")
        db.execute("ALTER TABLE org_members ADD CONSTRAINT reject_membership CHECK (false)")
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            call(db)
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM credits_history").fetchone()[0] == 0
        db.execute('ALTER TABLE org_members DROP CONSTRAINT reject_membership')

    def concurrent_login(_):
        with psycopg.connect(**cluster) as db:
            db.execute('SET LOCAL ROLE everydayai')
            return call(db)

    with ThreadPoolExecutor(max_workers=6) as workers:
        results = list(workers.map(concurrent_login, range(6)))
    assert len(set(results)) == 1 and results[0]
    with psycopg.connect(**cluster) as db:
        assert db.execute("SELECT count(*) FROM credits_history").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
        db.execute("UPDATE org_members SET status='disabled'")
        assert call(db) is None
        db.execute('DELETE FROM org_members')
        assert call(db) is None
        db.execute('DELETE FROM wecom_user_mappings')
        assert call(db) is None
        db.execute((SQL / 'rollback/399_desktop_admission_rollback.sql').read_text())
        assert db.execute("SELECT consumed_by FROM desktop_wecom_admissions").fetchone()[0] == results[0]
        db.execute(MIGRATION.read_text())
        db.execute(LOCK_CHANGE.read_text())
        assert call(db) is None
