"""Read-only review of the actual post-migration PostgreSQL writer inventory.

Run with the disposable Actor integration database. A changed digest requires
reviewing the writer's assignments and exercising them on the real column type
before updating fixtures/message_writers.json. A matching digest alone is not
evidence of runtime success. The independent transaction tests exercise that.
"""
import hashlib
import json
import os
from pathlib import Path
import re

import psycopg
import pytest


def _risk(body, message_trigger):
    # Over-approximate deliberately. Dynamic SQL can construct the relation name
    # in pieces or receive a statement via a variable, even with no table literal.
    if message_trigger:
        return "trigger"
    if re.search(r"(?i)(?<!['.])\bexecute\b", body):
        return "dynamic"
    if re.search(r"(?i)\bmessages\b", body) and re.search(r"(?i)\b(update|insert|merge|copy)\b", body):
        return "possible writer"
    return None


def _inventory(db):
    rows = db.execute("""
        SELECT p.oid::regprocedure::text,
               coalesce(pg_get_function_sqlbody(p.oid), p.prosrc),
               EXISTS (SELECT FROM pg_trigger t WHERE t.tgfoid=p.oid
                       AND t.tgrelid='public.messages'::regclass AND NOT t.tgisinternal)
          FROM pg_proc p JOIN pg_language l ON l.oid=p.prolang
         WHERE p.prokind IN ('f','p')
           AND ((p.pronamespace='public'::regnamespace AND l.lanname IN ('plpgsql','sql'))
                OR EXISTS (SELECT FROM pg_trigger t WHERE t.tgfoid=p.oid
                           AND t.tgrelid='public.messages'::regclass AND NOT t.tgisinternal))
         ORDER BY 1
    """)
    inventory = {}
    for signature, source, trigger in rows:
        category = _risk(source, trigger)
        if category:
            inventory[signature] = [category, hashlib.sha256(source.encode()).hexdigest()]
    return inventory


@pytest.mark.parametrize(("statement", "trigger", "category"), [
    ('UPDate /* writer */ "public".\n"messages" AS m SET content = value::TEXT', False, "possible writer"),
    ('INSERT\nINTO public.messages (content) VALUES (payload)', False, "possible writer"),
    ("EXECUTE format('UPDATE %I SET content=$1', tbl) USING body", False, "dynamic"),
    ("RETURN QUERY EXECUTE stmt", False, "dynamic"),
    ("eXecute'UPDATE ' || table_name || ' SET content=$1'", False, "dynamic"),
    ("NEW.content := body; RETURN NEW;", True, "trigger"),
    ("SELECT content FROM public.messages", False, None),
])
def test_inventory_includes_indirect_and_new_writers(statement, trigger, category):
    assert _risk(statement, trigger) == category


def test_complete_catalog_message_writers_have_been_reviewed():
    dsn = os.getenv("CONVERSATION_ACTOR_TEST_DATABASE_URL")
    if not dsn or os.getenv("RUN_CONVERSATION_ACTOR_DB_TEST") != "1":
        pytest.skip("Requires the explicit isolated Actor database with all migrations")
    with psycopg.connect(dsn) as db:
        db.execute("SET TRANSACTION READ ONLY")
        db.execute("SET LOCAL search_path=pg_catalog,public")
        assert db.execute("""
            SELECT atttypid::regtype::text FROM pg_attribute
            WHERE attrelid='public.messages'::regclass AND attname='content' AND NOT attisdropped
        """).fetchone() == ("jsonb",)
        actual = _inventory(db)
    fixture = Path(__file__).parent / "fixtures" / "message_writers.json"
    reviewed = json.loads(fixture.read_text())
    changed = sorted(key for key in actual.keys() | reviewed.keys() if actual.get(key) != reviewed.get(key))
    assert not changed, f"Review changed message writers / dynamic SQL on the complete catalog: {changed}"
