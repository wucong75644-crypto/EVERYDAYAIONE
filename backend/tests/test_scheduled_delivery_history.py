"""A real, socket-only ledger with and without the delivery evidence column."""
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg.rows import dict_row
import pytest

from services.scheduler.delivery_history import _project, project_run_deliveries
from tests.test_scheduled_task_draft_delete_integration import postgres_socket


def test_web_requires_exact_message_and_scope(postgres_socket):
    from contextlib import nullcontext
    org, owner, other, task_id, run, conv, web, wecom = [str(uuid4()) for _ in range(8)]
    task = dict(id=task_id, user_id=owner)
    target = dict(type="web", user_id=owner, conversation_id=conv)
    payload = dict(content=[{"type": "text", "text": "private"}])
    with psycopg.connect(host=postgres_socket, dbname="postgres", row_factory=dict_row) as conn:
        conn.execute("""
          CREATE TEMP TABLE scheduled_tasks(id uuid,org_id uuid,user_id uuid);
          CREATE TEMP TABLE scheduled_task_runs(id uuid,task_id uuid,org_id uuid);
          CREATE TEMP TABLE conversations(id uuid,user_id uuid,org_id uuid,scope_type text);
          CREATE TEMP TABLE messages(id uuid,conversation_id uuid,org_id uuid,role text,status text,content jsonb);
          CREATE TEMP TABLE scheduled_task_deliveries(id uuid,org_id uuid,task_id uuid,run_id uuid,
            target_context jsonb,payload jsonb,status text,attempt_count int,delivery_kind text DEFAULT 'result');
        """)
        conn.execute('INSERT INTO scheduled_tasks VALUES (%s,%s,%s)', (task_id,org,owner))
        conn.execute('INSERT INTO scheduled_task_runs VALUES (%s,%s,%s)', (run,task_id,org))
        conn.execute("INSERT INTO conversations VALUES (%s,%s,%s,'user')", (conv,owner,org))
        for identifier, context in [(web,target),(wecom,dict(type="wecom_user",chatid="secret"))]:
            conn.execute("""INSERT INTO scheduled_task_deliveries VALUES
                            (%s,%s,%s,%s,%s,%s,'delivered',1)""",
                         (identifier,org,task_id,run,Jsonb(context),Jsonb(payload)))
        db = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(conn)))

        def history(who=owner, organization=org):
            runs = [dict(id=run, result_message_id=web)]
            project_run_deliveries(db, runs, task, who, organization)
            assert "secret" not in str(runs) and "private" not in str(runs)
            return runs[0]

        assert history(other) == history(organization=other) == {"id":run}
        assert all(d["state"] == "unknown" for d in history()["deliveries"])
        conn.execute("""INSERT INTO messages VALUES (%s,%s,%s,'assistant','completed',%s)""",
                     (web,conv,org,Jsonb(payload["content"])))
        assert history()["result_message_id"] == web
        assert {"channel":"web","state":"saved"} in history()["deliveries"]
        conn.execute("ALTER TABLE scheduled_task_deliveries ADD COLUMN delivery_evidence jsonb")
        conn.execute("UPDATE conversations SET user_id=%s", (other,))
        assert "result_message_id" not in history()
        conn.execute("UPDATE conversations SET user_id=%s", (owner,))
        conn.execute("UPDATE messages SET content='[]'")
        assert all(d["state"] == "unknown" for d in history()["deliveries"])


@pytest.mark.parametrize("changes, expected", [
    ({}, "accepted"),
    ({"accepted":["a"],"item_key":"a"}, "partial"),
    ({"accepted":["a"],"state":"rejected"}, "rejected"),
    ({"accepted":["a"],"state":"retryable"}, "retryable"),
    ({"accepted":["a"],"state":"reserved"}, "reserved"),
    ({"accepted":["a"],"state":"unknown"}, "unknown"),
    ({"accepted":["b","b"]}, "unknown"),
    ({"accepted":["a","extra"]}, "unknown"),
    ({"items":[]}, "unknown"),
    ({"source_version":"stale"}, "unknown"),
    ({"target":dict(type="wecom_group",chatid="wrong")}, "unknown"),
])
def test_no_full_acceptance_without_complete_matching_evidence(changes, expected):
    from services.wecom.delivery_evidence import scheduled_version
    target = dict(type="wecom_group", chatid="secret")
    payload = dict(text="private")
    evidence = dict(source_version=scheduled_version("run","result",payload),
                    target=target, items=["a","b"], accepted=["a","b"], item_key="b", state="accepted")
    receipt = _project(dict(target_context=target, status="delivered", attempt_count=1,
                            payload=payload, run_id="run", evidence={**evidence, **changes}))
    assert receipt["state"] == expected
    assert set(receipt) <= {"channel","state","accepted_count","item_count"}


def test_dead_retryable_stops_without_losing_accepted_count():
    from services.wecom.delivery_evidence import scheduled_version
    target = dict(type="wecom_group", chatid="secret")
    payload = dict(text="private")
    evidence = dict(source_version=scheduled_version("run", "result", payload),
                    target=target, items=["a", "b"], accepted=["a"], item_key="b", state="retryable")
    row = dict(target_context=target, status="dead", attempt_count=8, payload=payload,
               run_id="run", evidence=evidence)
    assert _project(row) == dict(channel="wecom_group", state="stopped", accepted_count=1, item_count=2)


async def test_disabled_user_even_with_active_membership_cannot_list_runs(postgres_socket):
    from fastapi import HTTPException
    from unittest.mock import Mock
    from core.local_db import LocalDBClient
    from api.routes.scheduled_tasks import list_runs
    from services.websocket_manager import active_task_identity

    user, org = str(uuid4()), str(uuid4())
    dsn = psycopg.conninfo.make_conninfo(host=postgres_socket, dbname="postgres")
    with psycopg.connect(dsn) as conn:
        conn.execute("""
            CREATE TABLE users(id uuid, status text);
            CREATE TABLE organizations(id uuid, status text);
            CREATE TABLE org_members(user_id uuid, org_id uuid, status text);
        """)
        conn.execute("INSERT INTO users VALUES (%s,'active')", (user,))
        conn.execute("INSERT INTO organizations VALUES (%s,'active')", (org,))
        conn.execute("INSERT INTO org_members VALUES (%s,%s,'active')", (user, org))
    db = LocalDBClient(dsn)
    scoped = Mock()
    try:
        assert active_task_identity(db, user, org)
        with psycopg.connect(dsn) as conn:
            conn.execute("UPDATE users SET status='disabled' WHERE id=%s", (user,))
        with pytest.raises(HTTPException) as error:
            await list_runs(str(uuid4()), user, SimpleNamespace(org_id=org), scoped, db, 10)
        assert error.value.status_code == 403
        scoped.table.assert_not_called()
    finally:
        db.close()
