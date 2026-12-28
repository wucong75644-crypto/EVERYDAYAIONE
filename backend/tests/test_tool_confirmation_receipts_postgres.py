"""Actual approval_result, runtime role and isolated Actor leases."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from services import tool_confirmation_receipts as receipts
from tests.test_steer_receipts_postgres import (
    store, change_db, continuation_db, children_db, operation_db, task_db,
    composition_db, ecom_db, isolated_db,
)
from tests.test_skill_composition_postgres import seed


@pytest.fixture(scope="module")
def approvals(change_db):
    migration = Path(__file__).parents[1] / "migrations/239_conversation_actor_production_contract_compat.sql"
    schema = migration.read_text()
    with psycopg.connect(change_db) as c:
        c.execute(schema[schema.index("CREATE OR REPLACE FUNCTION public.append_conversation_control_command"):
                         schema.index("CREATE OR REPLACE FUNCTION public.materialize_actor_cancel_snapshot")])
    return change_db


@pytest.fixture
def case(approvals, store, monkeypatch):
    monkeypatch.setattr(receipts, "get_db", lambda: store)
    f = seed(approvals)
    scope = dict(user_id=f["user"], org_id=None, conversation_id=f["conv"], task_id=f["task"])
    return f, scope


def issue(f, scope, digest="first", timeout=60):
    return receipts.issue_confirmation(**scope, execution_token=f["token"],
                                       binding_digest=digest, timeout=timeout)


def test_receipt_is_queryable_after_worker_and_final_state(case):
    f, scope = case
    issued = issue(f, scope)
    key = issued["tool_call_id"]
    assert issue(f, scope) == issued
    assert key.startswith("approval2:") and f["token"] not in repr(issued)
    read = partial(receipts.confirmation_receipt, **scope, tool_call_id=key)
    consume = partial(receipts.consume_confirmation, **scope, execution_token=f["token"],
                      tool_call_id=key, binding_digest="first")
    assert read() == dict(status="pending", expires_at=issued["expires_at"])
    assert consume() is None
    assert read(approved="true") == {"status": "unconfirmed"}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda answer: read(approved=answer), (True, False)))
    assert sorted(r["status"] for r in results) == ["conflict", "recorded"]
    winner = results[0]["approved"]
    assert results[1]["approved"] is winner
    assert read(approved=winner) == read() == dict(status="recorded", approved=winner,
                                                   expires_at=issued["expires_at"])
    assert issue(f, scope) == issued
    with psycopg.connect(f["dsn"]) as c:
        row, = c.execute("""UPDATE conversation_control_events SET status='applied'
                          WHERE task_id=%s RETURNING payload""", (f["task"],)).fetchall()
        assert f["token"] not in repr(row)
    with pytest.raises(receipts.InvalidConfirmation):
        consume(binding_digest="changed")
    assert consume() is winner
    with pytest.raises(receipts.InvalidConfirmation):
        consume()
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE tasks SET status='completed',execution_token=NULL WHERE id=%s", (f["task"],))
    assert read()["approved"] is winner
    assert read(approved=not winner)["status"] == "conflict"


@pytest.mark.parametrize("change", [
    "execution_attempt=execution_attempt+1", "turn_id=gen_random_uuid()",
    "execution_token=gen_random_uuid()", "lease_expires_at=now()", "status='paused'",
])
def test_lost_generation_rejects_answer(case, change):
    f, scope = case
    key = issue(f, scope)["tool_call_id"]
    with psycopg.connect(f["dsn"]) as c:
        c.execute(f"UPDATE tasks SET {change} WHERE id=%s", (f["task"],))
    assert receipts.confirmation_receipt(**scope, tool_call_id=key, approved=True)["status"] == "unconfirmed"
    with psycopg.connect(f["dsn"]) as c:
        assert not c.execute("SELECT id FROM conversation_control_events WHERE task_id=%s", (f["task"],)).fetchone()


def test_expiry_revocation_and_live_non_actor(case):
    f, scope = case
    key = issue(f, scope, timeout=0.001)["tool_call_id"]
    read = partial(receipts.confirmation_receipt, **scope, tool_call_id=key, approved=False)
    with psycopg.connect(f["dsn"]) as c:
        c.execute("SELECT pg_sleep(0.01)")
    assert read()["status"] == "expired"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE tasks SET delivery_context='{}' WHERE id=%s", (f["task"],))
    assert read()["status"] == "unconfirmed"
    assert read(tool_call_id="local")["status"] == "legacy"
    for field in scope:
        assert read(**{field: str(uuid4())}, tool_call_id="local")["status"] == "unconfirmed"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE users SET status='inactive' WHERE id=%s", (f["user"],))
    assert read(tool_call_id="local")["status"] == "unconfirmed"


def test_parallel_calls_and_closing_do_not_interfere(case):
    f, scope = case
    first = issue(f, scope)["tool_call_id"]
    second = issue(f, scope, "another")["tool_call_id"]
    receipts.close_confirmation(**scope, tool_call_id=first, execution_token=f["token"])
    record = partial(receipts.confirmation_receipt, **scope, approved=False)
    assert record(tool_call_id=first)["status"] == "unconfirmed"
    assert record(tool_call_id=second)["approved"] is False
    assert issue(f, scope)["tool_call_id"] != first
    assert receipts.consume_confirmation(**scope, tool_call_id=second, execution_token=f["token"],
                                         binding_digest="another") is False


def test_concurrent_consume_is_single_use_even_past_pending_batch(case):
    f, scope = case
    key = issue(f, scope)["tool_call_id"]
    with psycopg.connect(f["dsn"]) as c:
        c.execute("""INSERT INTO conversation_control_events
                (conversation_id, task_id, event_type, dedupe_key)
                SELECT %s,%s,'tool_completed',i::text FROM generate_series(1,55) i""",
                  (f["conv"], f["task"]))
    assert receipts.confirmation_receipt(**scope, tool_call_id=key, approved=True)["approved"]

    def consume(_):
        try:
            return receipts.consume_confirmation(**scope, tool_call_id=key,
                                                 execution_token=f["token"], binding_digest="first")
        except receipts.InvalidConfirmation:
            return "closed"

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(consume, range(2))) == {True, "closed"}


def test_organization_channel_and_copied_task_window(case):
    f, scope = case
    org = str(uuid4())
    alias = "local-" + str(uuid4())
    with psycopg.connect(f["dsn"]) as c:
        c.execute("INSERT INTO organizations(id) VALUES(%s)", (org,))
        c.execute("INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)", (org, f["user"]))
        c.execute("ALTER TABLE conversations ALTER COLUMN user_id DROP NOT NULL")
        c.execute("""UPDATE conversations SET user_id=NULL,source='wecom',scope_type='channel',
                     scope_id='room',org_id=%s WHERE id=%s""", (org, f["conv"]))
        c.execute("""UPDATE tasks SET org_id=%s,client_task_id=%s,
                    delivery_context=delivery_context ||
                    '{"channel":"wecom","chattype":"group","chatid":"room","corp_id":"corp"}'
                    WHERE id=%s""", (org, alias, f["task"]))
    scope.update(org_id=org, task_id=alias)
    key = issue(f, scope)["tool_call_id"]
    read = partial(receipts.confirmation_receipt, **scope, tool_call_id=key)
    assert read()["status"] == "pending"
    assert read(org_id=None, approved=True)["status"] == "unconfirmed"
    clone = str(uuid4())
    with psycopg.connect(f["dsn"]) as c:
        c.execute("""INSERT INTO tasks (id,user_id,org_id,conversation_id,type,status,turn_id,
                        execution_token,lease_expires_at,delivery_context,execution_attempt)
                     SELECT %s,user_id,org_id,conversation_id,type,status,turn_id,
                        execution_token,lease_expires_at,delivery_context,execution_attempt
                     FROM tasks WHERE id=%s""", (clone, f["task"]))
    assert read(task_id=clone, approved=True)["status"] == "unconfirmed"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE conversations SET scope_id='elsewhere' WHERE id=%s", (f["conv"],))
    assert read(approved=True)["status"] == "unconfirmed"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE conversations SET scope_id='room' WHERE id=%s", (f["conv"],))
    assert read(approved=True)["status"] == "recorded"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("UPDATE org_members SET status='inactive' WHERE org_id=%s", (org,))
    assert read()["status"] == "unconfirmed"
    with pytest.raises(receipts.InvalidConfirmation):
        receipts.consume_confirmation(**scope, execution_token=f["token"], tool_call_id=key,
                                      binding_digest="first")


def test_malformed_event_does_not_approve_or_mask_old_decision(case):
    f, scope = case
    key = issue(f, scope)["tool_call_id"]
    read = partial(receipts.confirmation_receipt, **scope, tool_call_id=key)
    assert read(approved=False)["status"] == "recorded"
    with psycopg.connect(f["dsn"]) as c:
        c.execute("""UPDATE conversation_control_events SET payload=payload||'{"approved":"true"}'
                  WHERE task_id=%s""", (f["task"],))
    assert read()["status"] == "unconfirmed"
    assert read(approved=True)["status"] == "unconfirmed"
    with pytest.raises(receipts.InvalidConfirmation):
        receipts.consume_confirmation(**scope, execution_token=f["token"], tool_call_id=key,
                                      binding_digest="first")
