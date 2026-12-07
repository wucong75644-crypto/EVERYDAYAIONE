from unittest.mock import AsyncMock, patch
import pytest
from fastapi import HTTPException
from services.task_status_rate_limit import enforce_task_status_limit, STATUS_READ_LIMIT

@pytest.mark.asyncio
async def test_status_budget_shared_identity_and_retry_after():
    client = AsyncMock()
    client.eval.side_effect = [[STATUS_READ_LIMIT, 1601], [STATUS_READ_LIMIT + 1, 1601]]
    with patch('services.task_status_rate_limit.RedisClient.get_client', return_value=client):
        await enforce_task_status_limit('user', 'org')
        with pytest.raises(HTTPException) as error:
            await enforce_task_status_limit('user', 'org')
    assert error.value.status_code == 429
    assert error.value.headers['Retry-After'] == '2'
    assert error.value.detail['code'] == 'TASK_STATUS_RATE_LIMITED'
    assert client.eval.call_args_list[0].args[2] == client.eval.call_args_list[1].args[2]

@pytest.mark.asyncio
async def test_users_and_organizations_have_independent_keys():
    client = AsyncMock()
    client.eval.return_value = [1, 60000]
    with patch('services.task_status_rate_limit.RedisClient.get_client', return_value=client):
        for user, org in [('a', 'org'), ('b', 'org'), ('a', None), ('a', 'other')]:
            await enforce_task_status_limit(user, org)
    assert len({call.args[2] for call in client.eval.call_args_list}) == 4

@pytest.mark.asyncio
async def test_redis_failure_is_recoverable():
    with patch('services.task_status_rate_limit.RedisClient.get_client', side_effect=ConnectionError):
        with pytest.raises(HTTPException) as error:
            await enforce_task_status_limit('user', None)
    assert error.value.status_code == 503
    assert error.value.headers['Retry-After'] == '5'

@pytest.mark.asyncio
async def test_real_redis_atomic_budget_across_workers_and_expiry():
    """Use private, ephemeral Redis; never connect to a configured application DB."""
    import asyncio
    import shutil
    import subprocess
    import tempfile
    from redis.asyncio import Redis
    from redis.exceptions import ConnectionError as RedisConnectionError
    executable = shutil.which('redis-server')
    if not executable:
        pytest.skip('redis-server required for isolated cross-worker integration')
    with tempfile.TemporaryDirectory(prefix='task-status-', dir='/tmp') as directory:
        socket = f'{directory}/redis.sock'
        process = subprocess.Popen([executable, '--port', '0', '--unixsocket', socket,
                                    '--save', '', '--appendonly', 'no'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        clients = [Redis(unix_socket_path=socket) for _ in range(2)]
        try:
            for _ in range(200):
                try:
                    await clients[0].ping()
                    break
                except (OSError, ConnectionError, RedisConnectionError):
                    await asyncio.sleep(.01)
            else:
                pytest.fail('isolated Redis did not start')
            import itertools
            workers = itertools.cycle(clients)
            with patch('services.task_status_rate_limit.RedisClient.get_client', side_effect=lambda: next(workers)):
                # Five tabs, each checking four times/minute, fit the budget.
                await asyncio.gather(*(enforce_task_status_limit('tabs', None) for _ in range(20)))
                results = await asyncio.gather(
                    *(enforce_task_status_limit('same-user', 'org') for _ in range(STATUS_READ_LIMIT + 1)),
                    return_exceptions=True,
                )
                assert sum(result is None for result in results) == STATUS_READ_LIMIT
                rejected = [result for result in results if isinstance(result, HTTPException)]
                assert len(rejected) == 1 and rejected[0].status_code == 429
                assert 1 <= int(rejected[0].headers['Retry-After']) <= 60
                await enforce_task_status_limit('different-user', 'org')
                await enforce_task_status_limit('same-user', 'different-org')
                key = 'rate:task-status:same-user:org'
                assert 0 < await clients[1].pttl(key) <= 60000
                await clients[0].pexpire(key, 1)
                await asyncio.sleep(.01)
                await enforce_task_status_limit('same-user', 'org')
                assert await clients[0].get(key) == b'1'
        finally:
            for client in clients:
                await client.aclose()
            process.terminate()
            process.wait(timeout=5)


@pytest.mark.asyncio
async def test_actual_pending_route_exposes_retry_headers_and_validates_org_first():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from api.routes.task import router
    from api.deps import get_current_user_id, get_db, get_scoped_db
    from unittest.mock import MagicMock
    app = FastAPI()
    app.include_router(router, prefix='/api')
    database = MagicMock()
    database.table.return_value.select.return_value.eq.return_value.in_.return_value.order.return_value.execute.return_value.data = []
    database.table.return_value.select.return_value.eq.return_value.in_.return_value.gte.return_value.order.return_value.execute.return_value.data = []
    app.dependency_overrides[get_current_user_id] = lambda: 'verified-user'
    app.dependency_overrides[get_db] = lambda: database
    app.dependency_overrides[get_scoped_db] = lambda: database
    redis = AsyncMock()
    redis.eval.side_effect = [[1, 60000], [STATUS_READ_LIMIT + 1, 9999]]
    with patch('services.task_status_rate_limit.RedisClient.get_client', return_value=redis):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            ok = await client.get('/api/tasks/pending')
            assert ok.status_code == 200
            assert ok.json() == {'tasks': [], 'count': 0}
            limited = await client.get('/api/tasks/pending')
            assert limited.status_code == 429
            assert limited.headers['retry-after'] == '10'
            invalid = await client.get('/api/tasks/pending', headers={'X-Org-Id': 'unverified'})
            assert invalid.status_code == 400
            assert redis.eval.await_count == 2
            assert redis.eval.call_args.args[2] == 'rate:task-status:verified-user:personal'
