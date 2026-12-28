"""Exercise the 299 → 406 boundary on a test-owned database with a JSONB message column."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from tests.test_chat_image_lifecycle_postgres import (
    ROOT, connection, failed_source, publish, replay_sql,
    facts as facts, isolated_db as isolated_db,
    uncertain_task, worker_rpc,
)

UP = ROOT / "migrations/406_chat_image_message_content.sql"
DOWN = ROOT / "migrations/rollback/406_chat_image_message_content_rollback.sql"
SIGNATURE = "public.publish_chat_image_result(uuid,jsonb,text,text,boolean,uuid)"


def definition(db):
    return db.execute(
        "SELECT oid, pg_get_functiondef(oid), proowner, proacl FROM pg_proc WHERE oid=%s::regprocedure",
        (SIGNATURE,),
    ).fetchone()


@pytest.fixture(scope="module", autouse=True)
def jsonb_messages(isolated_db):
    # This module has its own lifecycle fixture database. Exercise the legacy
    # TEXT no-op before matching the application schema for all publications.
    with psycopg.connect(isolated_db) as db:
        original = definition(db)
        for script in (UP, DOWN):
            db.execute(script.read_text())
            assert definition(db) == original
        db.execute("ALTER TABLE messages ALTER COLUMN content TYPE jsonb USING content::jsonb")
        db.execute(UP.read_text())
        assert definition(db)[1] != original[1]
        db.execute(DOWN.read_text())
        assert definition(db) == original
        db.execute(UP.read_text())


def test_pending_result_survives_downgrade_and_publishes_once(facts):
    task, _ = uncertain_task(facts)
    result = Jsonb({"status": "success", "image_urls": ["result"]})
    assert worker_rpc(facts, "record_chat_image_provider_result", task, result)["outcome"] == "settling"
    with psycopg.connect(facts["dsn"]) as db:
        db.execute(DOWN.read_text())
    try:
        with pytest.raises(psycopg.errors.DatatypeMismatch):
            publish(facts, task, status="completed")
        with psycopg.connect(facts["dsn"]) as db:
            assert db.execute(
                "SELECT status FROM credit_transactions WHERE task_id=%s", (task,)
            ).fetchall() == [("pending",)]
    finally:
        with psycopg.connect(facts["dsn"]) as db:
            db.execute(UP.read_text())

    with connection(facts) as db, pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT publish_chat_image_result(%s,'[{}]','completed')", (task,))
    alien = {**facts, "org": str(uuid4())}
    with connection(alien, worker=True) as db, pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("SELECT publish_chat_image_result(%s,'[{}]','completed','',false,%s)", (task, alien["org"]))
    with ThreadPoolExecutor(3) as pool:
        outcomes = list(pool.map(lambda _: publish(facts, task, status="completed")["outcome"], range(3)))
    assert sorted(outcomes) == ["published", "replay", "replay"]
    with psycopg.connect(facts["dsn"]) as db:
        assert db.execute(
            """SELECT m.content, m.context_revision, c.context_revision, tx.status, m.credits_cost
               FROM tasks t JOIN messages m ON m.id=t.assistant_message_id
               JOIN conversations c ON c.id=t.conversation_id JOIN credit_transactions tx ON tx.task_id=t.id
               WHERE t.id=%s""", (task,)
        ).fetchall() == [([{"type": "image", "failed": False}], 1, 1, "confirmed", facts["snapshot"]["estimated_credits"])]


def test_refund_and_late_replay_are_atomic_with_jsonb_message(facts):
    from tests.test_chat_image_lifecycle_postgres import (
        test_platform_refund_and_cost_roll_back_with_message_failure as check_rollback,
    )

    check_rollback(facts)
    with psycopg.connect(facts["dsn"]) as db:
        task = db.execute("SELECT task_id FROM credit_transactions WHERE user_id=%s", (facts["user"],)).fetchone()[0]
    assert publish(facts, task, status="completed")["outcome"] == "replay"
    with psycopg.connect(facts["dsn"]) as db:
        assert db.execute(
            """SELECT tx.status, m.content, u.credits FROM credit_transactions tx
               JOIN users u ON u.id=tx.user_id JOIN tasks t ON t.id=tx.task_id
               JOIN messages m ON m.id=t.assistant_message_id WHERE tx.task_id=%s""", (task,)
        ).fetchall() == [("refunded", [{"type": "image", "failed": True}], 100)]


def test_old_publication_cannot_overwrite_retry_slot(facts):
    source = failed_source(facts)
    retry = replay_sql(facts, source, str(uuid4()))["task_id"]
    assert publish(facts, source, status="completed")["outcome"] == "superseded"
    with psycopg.connect(facts["dsn"]) as db:
        assert db.execute(
            """SELECT m.status, m.generation_params->>'task_id', m.content FROM tasks t
               JOIN messages m ON m.id=t.assistant_message_id WHERE t.id=%s""", (source,)
        ).fetchone() == ("pending", retry, [{"type": "image", "url": None}])


@pytest.mark.parametrize("drift", [
    f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO PUBLIC",
    f"ALTER FUNCTION {SIGNATURE} SECURITY DEFINER",
    f"ALTER FUNCTION {SIGNATURE} SET search_path = public",
])
def test_rollback_rejects_unreviewed_definition(isolated_db, drift):
    with psycopg.connect(isolated_db) as db, db.transaction(force_rollback=True):
        db.execute(drift)
        with pytest.raises(psycopg.errors.RaiseException, match="UNSUPPORTED_PUBLICATION_FUNCTION"):
            with db.transaction():
                db.execute(DOWN.read_text())
