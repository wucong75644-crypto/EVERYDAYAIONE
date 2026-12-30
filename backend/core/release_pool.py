"""Probe real psycopg connections before returning them to a managed pool."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import stat
import time

from psycopg.rows import tuple_row

_SQL = Path(__file__).with_name("release_probe.sql")
_SHA = "1bf037732ad1ed1577e66d42661f87ae352096e3393123623748c3ba076d49f9"
_FLAGS = ("ok", "role_ok", "boundary_ok", "conversation_ok", "scheduled_ok",
          "gate410_ok", "evidence_ok", "conversation_rpc", "scheduled_rpc", "rpc410")


def _need(value):
    if not value:
        raise RuntimeError("pool evidence unavailable")


def _probe():
    with os.fdopen(os.open(_SQL, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        _need(stat.S_ISREG(st.st_mode) and st.st_uid == Path(__file__).stat().st_uid and st.st_nlink == 1
              and not st.st_mode & 0o022 and 0 < st.st_size <= 65536)
        raw = f.read(65537)
    _need(hashlib.sha256(raw).hexdigest() == _SHA)
    return raw.decode("utf-8")


def _validate(conn, rows):
    _need(len(rows) == 1 and len(rows[0]) == 1)
    result = rows[0][0]
    _need(isinstance(result, dict) and all(result.get(k) is True for k in _FLAGS))
    _need(result["session_user"] == result["current_user"] == "everydayai"
          and result["database"] == conn.info.dbname
          and result["backend_pid"] == conn.info.backend_pid)
    _need(all(type(result[k]) is int and result[k] > 0
              for k in ("db_oid", "backend_pid", "started", "observed_at"))
          and 0 <= time.time() - result["observed_at"] <= 60)


def configure(guard):
    def check_connection(conn):
        try:
            guard.check_pool_context()
            with conn.transaction(force_rollback=True), conn.cursor(row_factory=tuple_row) as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute(_probe())
                _validate(conn, cur.fetchmany(2))
                guard.check_pool_context()
        except Exception:
            guard.reject_connection()
            conn.close()
            raise RuntimeError("managed connection refused") from None
    return check_connection


def configure_async(guard):

    async def check_connection(conn):
        try:
            guard.check_pool_context()
            async with conn.transaction(force_rollback=True), conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute("SET LOCAL statement_timeout = '5s'")
                await cur.execute(_probe())
                _validate(conn, await cur.fetchmany(2))
                guard.check_pool_context()
        except asyncio.CancelledError:
            guard.reject_connection()
            try:
                await conn.close()
            finally:
                raise
        except Exception:
            guard.reject_connection()
            await conn.close()
            raise RuntimeError("managed connection refused") from None
    return check_connection
