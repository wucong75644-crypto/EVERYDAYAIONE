"""Import the production ASGI entry point before its database lifespan, as uvicorn does."""
from pathlib import Path
import os
import subprocess
import sys


def test_production_import_does_not_construct_database_clients(tmp_path):
    program = """
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

from core import database, local_db

local, peer = MagicMock(), MagicMock()
peer.open, peer.close, peer.pool.wait = AsyncMock(), AsyncMock(), AsyncMock()
local_db.LocalDBClient = MagicMock(return_value=local)
local_db.AsyncLocalDBClient = MagicMock(return_value=peer)

import main
assert main.settings.is_production
local_db.LocalDBClient.assert_not_called()
local_db.AsyncLocalDBClient.assert_not_called()

@asynccontextmanager
async def runtime(app):
    assert database.get_db() is local
    assert await database.get_async_db() is peer
    local.pool.wait.assert_called_once()
    peer.pool.wait.assert_awaited_once()
    assert app.state.desktop_recovery.ledger.pool.connection() is local.pool.connection.return_value
    assert app.state.desktop_wecom.oauth.db.table('users') is local.table.return_value
    assert app.state.desktop_wecom.oauth.db.rpc('example', {}) is local.rpc.return_value
    yield

async def run():
    main._running_lifespan = runtime
    async with main.app.router.lifespan_context(main.app):
        assert main.app.state.database_ready
    assert not main.app.state.database_ready
    local_db.LocalDBClient.assert_called_once()
    local_db.AsyncLocalDBClient.assert_called_once()
    local.close.assert_called_once()
    peer.close.assert_awaited_once()

asyncio.run(run())
"""
    subprocess.run(
        [sys.executable, '-B', '-c', program], check=True, cwd=tmp_path, timeout=60,
        env=dict(PATH=os.environ['PATH'], HOME=str(tmp_path),
                 PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                 APP_ENV='production', DATABASE_URL='postgresql://127.0.0.1:1/test',
                 JWT_SECRET_KEY='synthetic-only', DASHSCOPE_API_KEY='synthetic-only',
                 FILE_WORKSPACE_ROOT=str(tmp_path / 'files')),
    )
