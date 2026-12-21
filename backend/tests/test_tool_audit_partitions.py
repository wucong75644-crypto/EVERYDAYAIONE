"""Real audit writes and calendar rollover on a disposable socket-only PostgreSQL."""

import asyncio
import getpass
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

import psycopg
import pytest

from core.local_db import AsyncLocalDBClient, LocalDBClient
from services.agent.tool_audit import ToolAuditEntry, record_tool_audit
from services.scheduler import tool_audit_partitions as maintenance
from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401

MIGRATIONS = Path(__file__).parents[1] / "migrations"
FIX = (MIGRATIONS / "394_tool_audit_partition_coverage.sql").read_text()
WRITE = """INSERT INTO public.tool_audit_log
           (task_id, conversation_id, user_id, org_id, tool_name, tool_call_id, created_at)
           VALUES ('task', 'conv', 'user', 'org', 'test', 'call', %s)"""


@pytest.fixture(scope="module")
def audit_db(postgres_socket):
    with psycopg.connect(host=postgres_socket, dbname="postgres", user=getpass.getuser(),
                         autocommit=True) as conn:
        conn.execute("CREATE ROLE everydayai LOGIN; CREATE ROLE everydayai_owner")
        conn.execute("GRANT CREATE ON SCHEMA public TO everydayai")
        with conn.transaction():
            conn.execute("SET LOCAL ROLE everydayai; SET LOCAL TIME ZONE 'Asia/Shanghai'")
            for migration in ("046_tool_audit_log.sql", "088_extend_tool_audit_log.sql",
                              "267_mcp_tool_audit_columns.sql"):
                conn.execute((MIGRATIONS / migration).read_text())
            # App can insert but cannot use RETURNING or read the parent table.
            conn.execute("""ALTER TABLE tool_audit_log ENABLE ROW LEVEL SECURITY;
                ALTER TABLE tool_audit_log FORCE ROW LEVEL SECURITY;
                CREATE POLICY app_write ON tool_audit_log TO everydayai USING (false) WITH CHECK (true)""")
        conn.execute("SET TIME ZONE 'UTC'")
        yield conn, psycopg.conninfo.make_conninfo(host=postgres_socket, dbname="postgres", user="everydayai")


def install(conn):
    # Match the release executor. DDL must run as the actual parent owner.
    conn.execute("SET LOCAL ROLE everydayai_owner")
    conn.execute(FIX)


def test_hole_rollover_fallback_and_rollback(audit_db):
    conn, _ = audit_db
    with conn.transaction(force_rollback=True):
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(WRITE, ("2031-12-15 00:00+08",))
        # Advance only the disposable database's calendar, not the worker clock.
        def at(date):
            return FIX.replace("statement_timestamp()", f"'{date} 00:00+08'::timestamptz")

        conn.execute("SET LOCAL ROLE everydayai_owner")
        conn.execute(at("2031-12-01"))
        conn.execute(WRITE, ("2031-12-31 15:59:59.999999+00",))
        conn.execute(WRITE, ("2031-12-31 16:00:00+00",))
        conn.execute(WRITE, ("2032-02-29 23:59:59+08",))
        conn.execute(WRITE, ("2032-03-01 00:00+08",))
        conn.execute(WRITE, ("2033-01-01 00:00+08",))
        rows = """SELECT tableoid::regclass::text, id, created_at FROM tool_audit_log ORDER BY created_at"""
        before = conn.execute(rows).fetchall()
        assert [r[0] for r in before] == [
            "tool_audit_log_2031_12", "tool_audit_log_2032_01", "tool_audit_log_2032_02",
            "tool_audit_log_default", "tool_audit_log_default"]
        # Abort after moving the March record. Its identity and route must roll back together.
        with conn.transaction(force_rollback=True):
            conn.execute(at("2032-03-01"))
            assert conn.execute(rows).fetchall()[3][0] == "tool_audit_log_2032_03"
        assert conn.execute(rows).fetchall() == before
        conn.execute(at("2032-03-01"))
        conn.execute(at("2032-03-01"))
        after = conn.execute(rows).fetchall()
        assert [r[1:] for r in after] == [r[1:] for r in before]
        assert after[3][0] == "tool_audit_log_2032_03" and after[4][0] == "tool_audit_log_default"
        assert conn.execute("SHOW timezone").fetchone()[0] == "UTC"


@pytest.mark.parametrize("conflict", ["unrelated", "bounds", "owner"])
def test_reject_conflicting_partition(audit_db, conflict):
    conn, _ = audit_db
    with conn.transaction(force_rollback=True):
        if conflict == "unrelated":
            conn.execute("CREATE TABLE tool_audit_log_2030_12(id int)")
        else:
            start = "2030-12-01 01:00+08" if conflict == "bounds" else "2030-12-01 00:00+08"
            conn.execute(f"""CREATE TABLE tool_audit_log_2030_12 PARTITION OF tool_audit_log
                            FOR VALUES FROM ('{start}') TO ('2031-01-01 00:00+08')""")
            if conflict == "bounds":
                conn.execute("ALTER TABLE tool_audit_log_2030_12 OWNER TO everydayai")
        with pytest.raises(psycopg.errors.RaiseException, match="PARTITION_INVALID"), conn.transaction():
            conn.execute(FIX.replace("statement_timestamp()", "'2030-12-10 00:00+08'::timestamptz"))
        assert conn.execute("SELECT to_regclass('tool_audit_log_2030_11')").fetchone() == (None,)


async def test_actual_rpc_and_tool_receipt(audit_db):
    conn, dsn = audit_db
    with conn.transaction():
        install(conn)
    app = LocalDBClient(dsn, min_size=1)
    worker = AsyncLocalDBClient(dsn, min_size=1)
    await worker.open()
    try:
        await asyncio.gather(*(worker.rpc("ensure_tool_audit_partitions").execute() for _ in range(3)))
        await record_tool_audit(app, ToolAuditEntry(
            task_id="task-1", conversation_id="c", user_id="u", org_id="org-1", tool_name="test",
            tool_call_id="call-1", turn=1, args_hash="hash", result_length=9, elapsed_ms=3,
            trace_id="trace", error_code="MCP_TIMEOUT", status="timeout"))
        conn.execute(WRITE, ("2200-01-01 00:00+08",))
        leaf = conn.execute("SELECT tableoid::regclass::text FROM tool_audit_log WHERE task_id='task-1'").fetchone()[0]
        for table in ("tool_audit_log", leaf, "tool_audit_log_default"):
            assert app.table(table).select("id").execute().data == []
        assert conn.execute("SELECT count(*) FROM pg_policies WHERE tablename='tool_audit_log_default'").fetchone() == (0,)
        row = conn.execute("""SELECT tableoid::regclass::text =
                to_char(created_at AT TIME ZONE 'Asia/Shanghai', '"tool_audit_log_"YYYY_MM'),
                org_id, tool_call_id, trace_id, error_code, status
                FROM tool_audit_log WHERE task_id = 'task-1'""").fetchall()
        assert row == [(True, "org-1", "call-1", "trace", "MCP_TIMEOUT", "timeout")]
        assert conn.execute("""SELECT has_function_privilege('everydayai_owner',
            'public.ensure_tool_audit_partitions()', 'EXECUTE')""").fetchone() == (False,)
    finally:
        app.close()
        await worker.close()


async def test_check_at_start_retry_then_normal_interval():
    db = Mock()
    db.rpc.return_value.execute = AsyncMock(side_effect=[RuntimeError("private row"), None])
    with (patch.object(maintenance.asyncio, "sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError])) as sleep,
          patch.object(maintenance, "logger") as log, pytest.raises(asyncio.CancelledError)):
        await maintenance.tool_audit_partition_loop(db)
    assert db.rpc.call_args_list == [call("ensure_tool_audit_partitions", {})] * 2
    assert sleep.await_args_list == [call(900), call(86400)]
    log.error.assert_called_once()
    assert "private row" not in str(log.error.call_args)
