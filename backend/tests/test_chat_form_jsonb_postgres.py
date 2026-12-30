"""Exercise the real 247/250 functions and 401 in a socket-only test cluster."""
from concurrent.futures import ThreadPoolExecutor
import getpass
import json
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

MIGRATIONS = Path(__file__).parents[1] / "migrations"
UP = "401_chat_form_jsonb.sql"
DOWN = "rollback/401_chat_form_jsonb_rollback.sql"
TRANSITION = "SELECT transition_chat_form_state(%s,%s,'inner','open','submitting')"
ATTACH = "SELECT attach_chat_form_changeset(%s,%s,%s,'inner',%s,'done')"


@pytest.fixture
def form_db(chat_image_postgres_socket):
    admin = psycopg.conninfo.make_conninfo(
        host=chat_image_postgres_socket, user=getpass.getuser(), dbname="postgres"
    )
    name = "form_" + uuid4().hex
    with psycopg.connect(admin, autocommit=True) as conn:
        for role in ("everydayai", "everydayai_owner", "form_untrusted"):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            yield psycopg.conninfo.make_conninfo(admin, dbname=name)
        finally:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def bootstrap(db, storage):
    db.execute("GRANT CREATE, USAGE ON SCHEMA public TO everydayai, everydayai_owner")
    db.execute(sql.SQL("CREATE TABLE messages(id uuid PRIMARY KEY, conversation_id uuid,"
                       " role text, content {})").format(sql.Identifier(storage)))
    db.execute("CREATE TABLE change_sets(id uuid PRIMARY KEY, org_id uuid)")
    db.execute("GRANT SELECT, UPDATE ON messages TO everydayai")
    db.execute("GRANT SELECT ON change_sets TO everydayai")
    with db.transaction():
        db.execute("SET LOCAL ROLE everydayai")
        db.execute((MIGRATIONS / "247_scheduled_task_nested_form_state_array_path.sql").read_text())
        db.execute("SET LOCAL ROLE everydayai_owner")
        db.execute((MIGRATIONS / "250_chat_changeset_reference.sql").read_text())


def migrate(db, filename):
    with db.transaction():
        db.execute("SET LOCAL ROLE everydayai_owner")
        db.execute((MIGRATIONS / filename).read_text())
        assert db.execute("SELECT current_user=session_user").fetchone()[0]


def definitions(db):
    rows = db.execute("""
        SELECT oid, proowner, proacl, prosecdef, proconfig,
               has_function_privilege('form_untrusted', oid, 'EXECUTE'), prosrc
          FROM pg_proc WHERE proname IN ('transition_chat_form_state','attach_chat_form_changeset')
         ORDER BY oid
    """).fetchall()
    assert len(rows) == 2 and all(not row[3] and not row[5] for row in rows)
    return rows


@pytest.mark.parametrize("storage", ["jsonb", "text"])
def test_form_roundtrip(form_db, storage):
    ids = (uuid4(), uuid4())
    org, change, other = uuid4(), uuid4(), uuid4()
    content = [{"type": "text", "text": "original"},
               {"type": "form", "form_id": "outer", "status": "submitted",
                "next_form": {"type": "form", "form_id": "inner", "error_message": "retry"}}]
    barrier = Barrier(2)

    def transition(_):
        with psycopg.connect(form_db) as worker:
            worker.execute("SET LOCAL ROLE everydayai")
            barrier.wait(timeout=10)
            return worker.execute(TRANSITION, ids).fetchone()[0]["outcome"]

    with psycopg.connect(form_db, autocommit=True) as db:
        bootstrap(db, storage)
        db.execute("INSERT INTO messages VALUES (%s,%s,'assistant',%s)", (*ids, json.dumps(content)))
        db.execute("INSERT INTO change_sets VALUES (%s,%s),(%s,%s)", (change, org, other, org))
        before = definitions(db)
        if storage == "jsonb":
            for query, args in ((TRANSITION, ids), (ATTACH, (*ids, org, change))):
                with pytest.raises(psycopg.errors.DatatypeMismatch):
                    db.execute(query, args)
        migrate(db, UP)
        after = definitions(db)
        assert [r[:-1] for r in after] == [r[:-1] for r in before]
        assert (after == before) == (storage == "text")
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(transition, range(2))) == ["state_conflict", "transitioned"]
        with db.transaction():
            db.execute("SET LOCAL ROLE everydayai")
            for tenant, target, expected in [
                (uuid4(), change, "changeset_missing"), (org, change, "transitioned"),
                (org, change, "existing"), (org, other, "state_conflict"),
            ]:
                assert db.execute(ATTACH, (*ids, tenant, target)).fetchone()[0]["outcome"] == expected
        content[1]["next_form"] = dict(type="form", form_id="inner", status="submitted",
                                       change_set_id=str(change), result_message="done")
        for migration in (DOWN, UP):
            migrate(db, migration)
            assert definitions(db) == (before if migration == DOWN else after)
            assert db.execute("SELECT content::jsonb FROM messages").fetchone()[0] == content


@pytest.mark.parametrize("direction", [UP, DOWN])
def test_form_definition_drift_is_atomic(form_db, direction):
    with psycopg.connect(form_db, autocommit=True) as db:
        bootstrap(db, "jsonb")
        if direction == DOWN:
            migrate(db, UP)
        definition = db.execute(
            "SELECT pg_get_functiondef(oid) FROM pg_proc WHERE proname='attach_chat_form_changeset'"
        ).fetchone()[0]
        db.execute(definition.replace("changeset_missing", "other_result"))
        before = definitions(db)
        with pytest.raises(psycopg.errors.RaiseException, match="CHAT_FORM_UNSUPPORTED_FUNCTION"):
            migrate(db, direction)
        assert definitions(db) == before
