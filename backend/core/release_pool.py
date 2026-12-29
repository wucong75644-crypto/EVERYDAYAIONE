"""Probe real psycopg connections before returning them to a managed pool."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time

from psycopg.rows import tuple_row

_SQL = Path("/usr/local/libexec/everydayai-release/probe.sql")
_SHA = "1bf037732ad1ed1577e66d42661f87ae352096e3393123623748c3ba076d49f9"
_SOCKET = "/run/everydayai/pool.sock"
_FLAGS = ("ok", "role_ok", "boundary_ok", "conversation_ok", "scheduled_ok",
          "gate410_ok", "evidence_ok", "conversation_rpc", "scheduled_rpc", "rpc410")


def _need(value):
    if not value:
        raise RuntimeError("pool evidence unavailable")


def _probe():
    _need(_SQL.resolve(strict=True) == _SQL)
    for directory in _SQL.parents:
        meta = directory.stat()
        _need(meta.st_uid == 0 and not meta.st_mode & 0o022)
    with os.fdopen(os.open(_SQL, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        _need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1
              and not st.st_mode & 0o022 and 0 < st.st_size <= 65536)
        raw = f.read(65537)
    _need(hashlib.sha256(raw).hexdigest() == _SHA)
    return raw.decode("utf-8")


def _message(conn, lease, rows, kind):
    _need(len(rows) == 1 and len(rows[0]) == 1)
    result = rows[0][0]
    _need(isinstance(result, dict) and all(result.get(k) is True for k in _FLAGS))
    _need(result["session_user"] == result["current_user"] == "everydayai"
          and result["database"] == conn.info.dbname
          and result["backend_pid"] == conn.info.backend_pid)
    _need(all(type(result[k]) is int and result[k] > 0
              for k in ("db_oid", "backend_pid", "started", "observed_at"))
          and 0 <= time.time() - result["observed_at"] <= 60)
    lease.check_pool_context()
    return json.dumps(dict(role=lease.role, pool=kind, generation=lease.generation,
                           build=lease.build, probe=_SHA, result=result),
                      allow_nan=False, separators=(",", ":")).encode() + b"\n"


def _peer(sock):
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    _need(uid == 0)


def _notify(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(_SOCKET)
        _peer(sock)
        sock.sendall(payload)
        _need(sock.recv(3, socket.MSG_WAITALL) == b"OK\n")


async def _notify_async(payload):
    reader, writer = await asyncio.open_unix_connection(_SOCKET)
    try:
        _peer(writer.get_extra_info("socket"))
        writer.write(payload)
        await writer.drain()
        _need(await reader.readexactly(3) == b"OK\n")
    finally:
        writer.close()
        await writer.wait_closed()


def configure(lease):
    def check_connection(conn):
        try:
            lease.check_pool_context()
            with conn.transaction(force_rollback=True), conn.cursor(row_factory=tuple_row) as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute(_probe())
                _notify(_message(conn, lease, cur.fetchmany(2), "sync"))
                lease.check_pool_context()
        except Exception:
            lease.reject_connection()
            conn.close()
            raise RuntimeError("managed connection refused") from None
    return check_connection


def configure_async(lease, kind="async"):
    _need(kind in ("async", "knowledge"))

    async def check_connection(conn):
        try:
            lease.check_pool_context()
            async with conn.transaction(force_rollback=True), conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute("SET LOCAL statement_timeout = '5s'")
                await cur.execute(_probe())
                await asyncio.wait_for(_notify_async(_message(conn, lease, await cur.fetchmany(2), kind)), 5)
                lease.check_pool_context()
        except asyncio.CancelledError:
            lease.reject_connection()
            try:
                await conn.close()
            finally:
                raise
        except Exception:
            lease.reject_connection()
            await conn.close()
            raise RuntimeError("managed connection refused") from None
    return check_connection
