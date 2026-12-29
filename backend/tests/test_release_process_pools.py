"""Managed startup uses each process's own two singletons, even on recovery."""
import asyncio
from contextlib import asynccontextmanager
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import database as db, database_guard as gate, local_db, release_pool


ROLES = ("api", "actor", "sync", "wecom")


@pytest.fixture
def clients(monkeypatch):
    monkeypatch.setattr(gate, "_current", None)
    monkeypatch.setattr(gate, "_production", lambda: True)
    monkeypatch.setattr(db, "_local_db_client", None)
    monkeypatch.setattr(db, "_async_db_client", None)
    monkeypatch.setattr(db, "get_settings", lambda: SimpleNamespace(
        database_url="unused", db_pool_min=2, db_pool_max=4))
    local, peer = MagicMock(), MagicMock()
    peer.open = AsyncMock()
    peer.close = AsyncMock()
    peer.pool.wait = AsyncMock()
    monkeypatch.setattr(local_db, "LocalDBClient", MagicMock(return_value=local))
    monkeypatch.setattr(local_db, "AsyncLocalDBClient", MagicMock(return_value=peer))
    return local, peer


@pytest.mark.parametrize("role", ROLES)
async def test_warm_both_before_open_and_disallow_replacement(role, clients, monkeypatch):
    local, peer = clients
    guard = gate.DatabaseGuard(role)
    monkeypatch.setattr(gate, "_current", guard)
    with pytest.raises(RuntimeError, match="warming"):
        db.get_db()
    with pytest.raises(RuntimeError, match="warming"):
        await db.get_async_db()
    await guard.prepare_pool()
    local.pool.wait.assert_called_once()
    local.pool.connection.return_value.__enter__.assert_called_once()
    peer.open.assert_awaited_once()
    peer.pool.wait.assert_awaited_once()
    peer.pool.connection.return_value.__aenter__.assert_awaited_once()
    assert guard.pool_ready
    assert db.get_db() is local
    assert await db.get_async_db() is peer
    await db.close_async_db()
    with pytest.raises(RuntimeError, match="warming"):
        await db.get_async_db()
    assert local_db.AsyncLocalDBClient.call_count == 1
    guard.reject_connection()
    with pytest.raises(RuntimeError, match="unavailable"):
        db.get_db()
    await guard.cleanup()
    local.close.assert_called_once()
    peer.close.assert_awaited_once()
    assert db._local_db_client is db._async_db_client is None


@pytest.mark.parametrize("role", ROLES[1:])
@pytest.mark.parametrize("failure", ["sync", "async", "cancel"])
async def test_no_worker_on_incomplete_preheat(role, failure, clients):
    local, peer = clients
    worker = AsyncMock()
    if failure == "sync":
        local.pool.wait.side_effect = RuntimeError("denied")
    elif failure == "async":
        peer.pool.wait.side_effect = RuntimeError("denied")
    else:
        peer.pool.wait.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
        await asyncio.wait_for(gate.run_worker(role, worker), timeout=3)
    worker.assert_not_awaited()
    local.close.assert_called_once()
    assert peer.close.await_count == int(failure != "sync")
    assert db._local_db_client is db._async_db_client is gate.current_guard() is None


async def test_unknown_process_cannot_opt_out(clients):
    with pytest.raises(RuntimeError, match="unknown service process"):
        await gate.run_worker("other", AsyncMock())
    assert gate.current_guard() is None


async def test_unmanaged_development_stays_lazy(monkeypatch, clients):
    monkeypatch.setattr(gate, "_production", lambda: False)
    async with gate.checked_pools("actor"):
        assert gate.current_guard() is None
        assert db.get_db() is clients[0]
        assert db._async_db_client is None
        assert await db.get_async_db() is clients[1]


@pytest.mark.parametrize("role", ROLES)
async def test_ready_only_after_both_pools(role, clients, capsys):
    async with gate.checked_pools(role):
        gate.require_database_ready()
        assert clients[0].pool.wait.called and clients[1].pool.wait.await_count == 1
        assert f"RELEASE_POOLS_READY role={role} pid={os.getpid()}" in capsys.readouterr().err
    assert gate.current_guard() is None


async def test_api_never_serves_before_lifespan_or_after_shutdown(clients):
    app = SimpleNamespace(state=SimpleNamespace())
    send, handler = AsyncMock(), AsyncMock()
    middleware = gate.DatabaseReadyMiddleware(handler)
    scope = {"app": app, "type": "http", "path": "/api/health", "method": "GET"}

    @asynccontextmanager
    async def startup(application):
        gate.require_database_ready()
        yield

    await middleware(scope, None, send)
    assert send.await_args_list[0].args[0]["status"] == 503
    handler.assert_not_awaited()
    async with gate.api_lifespan(app, startup):
        await middleware(scope, None, send)
        handler.assert_awaited_once()
    await middleware(dict(scope, type="websocket"), None, send)
    assert send.await_args.args[0] == {"type": "websocket.close", "code": 1013}
    handler.assert_awaited_once()


def _result():
    return {**dict.fromkeys(release_pool._FLAGS, True), "session_user": "everydayai",
            "current_user": "everydayai", "database": "sample", "backend_pid": 32,
            "db_oid": 1, "started": 1, "observed_at": int(time.time())}


@pytest.mark.parametrize("flag", [*release_pool._FLAGS, "current_user", "backend_pid"])
def test_replacement_rejects_privilege_drift(flag):
    conn = MagicMock()
    conn.info = SimpleNamespace(dbname="sample", backend_pid=32)
    cur = conn.cursor.return_value.__enter__.return_value
    guard = gate.DatabaseGuard("actor")
    check = release_pool.configure(guard)
    result = _result()
    cur.fetchmany.return_value = [(result,)]
    check(conn)
    cur.execute.assert_any_call("SET TRANSACTION READ ONLY")
    cur.execute.assert_any_call(release_pool._probe())
    result[flag] = False
    with pytest.raises(RuntimeError, match="refused"):
        check(conn)
    conn.close.assert_called_once()
    assert guard.failed.is_set()


async def test_async_replacement_rejects_modified_probe(monkeypatch, tmp_path):
    conn = MagicMock()
    conn.info = SimpleNamespace(dbname="sample", backend_pid=32)
    conn.close = AsyncMock()
    cur = conn.cursor.return_value.__aenter__.return_value
    cur.fetchmany = AsyncMock(return_value=[(_result(),)])
    guard = gate.DatabaseGuard("sync")
    check = release_pool.configure_async(guard)
    await check(conn)
    cur.execute.assert_any_await("SET TRANSACTION READ ONLY")
    probe = tmp_path / "probe.sql"
    probe.write_text("SELECT true")
    monkeypatch.setattr(release_pool, "_SQL", probe)
    with pytest.raises(RuntimeError, match="refused"):
        await check(conn)
    conn.close.assert_awaited_once()
    assert guard.failed.is_set()
