"""Chat settlement against a disposable socket-only DB, with real turn closure."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import psycopg
import pytest

from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401

SQL = Path(__file__).parents[1] / "migrations"
UP = SQL / "399_chat_credit_task_link.sql"
DOWN = SQL / "rollback/399_chat_credit_task_link_rollback.sql"


@pytest.fixture(scope="module")
def cluster(postgres_socket):
    with psycopg.connect(host=postgres_socket, dbname="postgres") as c:
        c.execute("""
            CREATE ROLE everydayai LOGIN;
            GRANT CREATE ON SCHEMA public TO everydayai;
            SET LOCAL ROLE everydayai;
            CREATE TYPE credits_change_type AS ENUM ('conversation_cost');
            CREATE TABLE users(id uuid PRIMARY KEY, credits int, updated_at timestamptz);
            CREATE TABLE credits_history(
                id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid, org_id uuid,
                related_id uuid, description text, change_type credits_change_type,
                change_amount int, balance_after int);
            CREATE TABLE conversations(
                id uuid PRIMARY KEY, org_id uuid, context_revision bigint DEFAULT 0,
                last_closed_message_id uuid, active_serial_task_id uuid, actor_updated_at timestamptz);
            CREATE TABLE messages(
                id uuid PRIMARY KEY, org_id uuid, conversation_id uuid, role text, turn_id uuid,
                reply_to_message_id uuid, status text, content jsonb, credits_cost int,
                generation_params jsonb, context_revision bigint, message_kind text, is_error boolean);
            CREATE TABLE tasks(
                id uuid PRIMARY KEY, user_id uuid, org_id uuid, conversation_id uuid,
                type text DEFAULT 'chat', status text DEFAULT 'running', model_id text DEFAULT 'model',
                delivery_context jsonb DEFAULT '{"actor":true}', turn_id uuid,
                input_message_id uuid, assistant_message_id uuid, execution_token uuid,
                lease_expires_at timestamptz DEFAULT now() + interval '5 minutes',
                completed_at timestamptz, credits_used int, total_credits int,
                result jsonb, terminal_reason text);
        """)
        source = (SQL / "120_turn_revision_foundation.sql").read_text()
        start = source.index("CREATE OR REPLACE FUNCTION close_generation_turn(")
        c.execute(source[start:source.index("$$;", start) + 3])
        c.execute(UP.read_text())
    return psycopg.conninfo.make_conninfo(host=postgres_socket, dbname="postgres", user="everydayai")


def turn(c, user, org):
    task, conv, token, tid, start, end = (uuid4() for _ in range(6))
    c.execute("INSERT INTO conversations(id,org_id) VALUES (%s,%s)", (conv, org))
    c.execute("""INSERT INTO messages(id,org_id,conversation_id,turn_id,role,reply_to_message_id)
                 VALUES (%s,%s,%s,%s,'user',NULL), (%s,%s,%s,%s,'assistant',%s)""",
              (start, org, conv, tid, end, org, conv, tid, start))
    c.execute("""INSERT INTO tasks(id,user_id,org_id,conversation_id,execution_token,turn_id,
                                  input_message_id,assistant_message_id)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (task, user, org, conv, token, tid, start, end))
    return task, token, end


def commit(c, attempt, cost=6):
    return c.execute("SELECT commit_generation_turn(%s,%s,%s,'[]','{}',%s)",
                     (*attempt, cost)).fetchone()[0]["outcome"]


def ledger(c, user):
    return c.execute("""SELECT related_id,org_id,change_amount FROM credits_history
                        WHERE user_id=%s""", (user,)).fetchall()


@pytest.mark.parametrize("org", [None, UUID(int=1)])
def test_same_user_equal_cost_concurrent_replay_and_free(cluster, org):
    user = uuid4()
    with psycopg.connect(cluster) as c:
        c.execute("INSERT INTO users VALUES (%s,50)", (user,))
        first, second, free = [turn(c, user, org) for _ in range(3)]
    barrier = Barrier(3, timeout=10)

    def dispatch(attempt):
        with psycopg.connect(cluster) as worker:
            barrier.wait()
            return commit(worker, attempt)

    with ThreadPoolExecutor(3) as pool:
        outcomes = list(pool.map(dispatch, [first, second, first]))
    assert sorted(outcomes) == ["already_committed", "committed", "committed"]
    with psycopg.connect(cluster) as c:
        assert commit(c, free, 0) == "committed"
        rows = ledger(c, user)
        assert len(rows) == 2 and set(rows) == {(first[0], org, -6), (second[0], org, -6)}
        assert c.execute("SELECT credits FROM users WHERE id=%s", (user,)).fetchone() == (38,)


def test_conflicting_receipt_rolls_back_entire_turn(cluster):
    with psycopg.connect(cluster) as c:
        user = uuid4()
        c.execute("INSERT INTO users VALUES (%s,50)", (user,))
        attempt = turn(c, user, uuid4())
        with c.transaction(force_rollback=True):
            c.execute("ALTER TABLE credits_history ALTER related_id SET DEFAULT gen_random_uuid()")
            with pytest.raises(psycopg.errors.RaiseException, match="ACTOR_COMMIT_CREDIT_LINK_MISMATCH"):
                with c.transaction():
                    commit(c, attempt)
            assert ledger(c, user) == []
            assert c.execute("SELECT credits FROM users WHERE id=%s", (user,)).fetchone() == (50,)
            assert c.execute("SELECT status FROM tasks WHERE id=%s", (attempt[0],)).fetchone() == ("running",)
        assert commit(c, attempt) == "committed"


def test_rollback_keeps_links_and_upgrade_leaves_legacy_receipts_unbound(cluster):
    with psycopg.connect(cluster) as c:
        user = uuid4()
        c.execute("INSERT INTO users VALUES (%s,50)", (user,))
        paid, legacy = turn(c, user, None), turn(c, user, None)
        assert commit(c, paid) == "committed"
        c.execute(DOWN.read_text())
        assert commit(c, paid) == "already_committed"
        assert commit(c, legacy) == "committed"
        c.execute(UP.read_text())
        assert commit(c, legacy) == "already_committed"
        rows = ledger(c, user)
        assert len(rows) == 2 and set(rows) == {(paid[0], None, -6), (None, None, -6)}
