"""Startup jobs share neither a lock token nor an external Redis instance."""
import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis

from core.redis import RedisClient


@pytest.mark.asyncio
async def test_each_startup_job_releases_only_its_own_lease(monkeypatch):
    from main import _recover_startup_tasks

    binary = shutil.which('redis-server')
    if not binary:
        pytest.skip('redis-server required for isolated lease checks')
    with tempfile.TemporaryDirectory(dir='/tmp') as root:
        socket = Path(root) / 'redis.sock'
        server = subprocess.Popen([binary, '--port', '0', '--unixsocket', str(socket),
                                   '--save', '', '--appendonly', 'no'], cwd=root, stdout=subprocess.DEVNULL)
        redis = Redis(unix_socket_path=str(socket), decode_responses=True)
        try:
            for _ in range(100):
                if socket.exists():
                    break
                await asyncio.sleep(.02)
            assert await redis.ping()
            monkeypatch.setattr(RedisClient, 'get_client', AsyncMock(return_value=redis))
            release = AsyncMock(wraps=RedisClient.release_lock)
            monkeypatch.setattr(RedisClient, 'release_lock', release)
            first, second = 'orphan_task_recovery', 'interrupt_anchor_reconcile'
            recover = AsyncMock(return_value=0)
            reconcile = AsyncMock(return_value={})
            monkeypatch.setattr('services.task_recovery.recover_orphan_tasks', recover)
            monkeypatch.setattr('services.handlers.interrupt_anchor.reconcile_interrupted_messages', reconcile)
            for busy in ((), (first,), (second,), (first, second), ()):
                held = {key: await RedisClient.acquire_lock(key) for key in busy}
                for mock in (recover, reconcile, release):
                    mock.reset_mock()
                await _recover_startup_tasks(None)
                assert [recover.await_count, reconcile.await_count] == [int(k not in busy) for k in (first, second)]
                assert [c.args[0] for c in release.await_args_list] == [k for k in (first, second) if k not in busy]
                for key in (first, second):
                    assert await redis.get('lock:' + key) == held.get(key)
                for key, token in held.items():
                    assert await release(key, token)
            async def renew(_):
                await redis.pexpire('lock:' + first, 1)
                await asyncio.sleep(.03)
                assert await RedisClient.acquire_lock(first)
                raise RuntimeError('isolated job failure')
            recover.side_effect = renew
            reconcile.side_effect = RuntimeError('isolated reconcile failure')
            await _recover_startup_tasks(None)
            assert await redis.get('lock:' + first)
            assert not await redis.get('lock:' + second)
        finally:
            await redis.aclose()
            server.terminate()
            server.wait(timeout=5)
