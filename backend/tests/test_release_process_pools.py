"""Managed startup uses each process's own two singletons, even on recovery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import database as db, release_gate as gate, local_db


ROLES = ("api", "actor", "sync", "wecom")


@pytest.fixture
def clients(monkeypatch):
    monkeypatch.setattr(gate, "_current", None)
    monkeypatch.setattr(gate, "_mode", lambda: (True, True))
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
    monkeypatch.setattr(gate.Admission, "check_pool_context", lambda self: None)
    return local, peer


@pytest.mark.parametrize("role", ROLES)
async def test_warm_both_before_open_and_disallow_replacement(role, clients):
    local, peer = clients
    lease = gate.bind(role)
    assert gate.pool_lease() is lease
    with pytest.raises(RuntimeError, match="warming"):
        db.get_db()
    with pytest.raises(RuntimeError, match="warming"):
        await db.get_async_db()
    await lease.prepare_pool()
    local.pool.wait.assert_called_once()
    local.pool.connection.return_value.__enter__.assert_called_once()
    peer.open.assert_awaited_once()
    peer.pool.wait.assert_awaited_once()
    peer.pool.connection.return_value.__aenter__.assert_awaited_once()
    assert lease.pool_ready and not lease.active
    assert db.get_db() is local
    assert await db.get_async_db() is peer
    await db.close_async_db()
    with pytest.raises(RuntimeError, match="warming"):
        await db.get_async_db()
    assert local_db.AsyncLocalDBClient.call_count == 1
    lease.reject_connection()
    with pytest.raises(RuntimeError, match="unavailable"):
        db.get_db()
    await lease.cleanup()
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
    assert db._local_db_client is db._async_db_client is gate.pool_lease() is None


def test_unknown_process_cannot_opt_out(clients):
    with pytest.raises(RuntimeError, match="unknown release process"):
        gate.bind("other")
    assert gate.pool_lease() is None


async def test_unmanaged_development_stays_lazy(monkeypatch, clients):
    monkeypatch.setattr(gate, "_mode", lambda: (False, False))
    assert gate.bind("actor") is None
    assert db.get_db() is clients[0]
    assert db._async_db_client is None
    assert await db.get_async_db() is clients[1]
