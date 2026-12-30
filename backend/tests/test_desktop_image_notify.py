"""Desktop receipt recovery with disposable Postgres, Redis and a synthetic supplier."""
import asyncio
from datetime import datetime
from uuid import uuid4

import httpx
import pytest

from tests import test_desktop_image_queue as q

api = q.api
pool = q.pool
subject = q.subject
playback_redis_socket = q.playback_redis_socket
BATCH = '/api/desktop/images/status'


async def recover(api, **headers):
    res = await api.http.post(BATCH, json={'recover': True}, headers=headers)
    assert res.status_code == 200, res.text
    return [item['request_id'] for item in res.json()['data']]


async def status(api, ids, **headers):
    response = await api.http.post(BATCH, json={'request_ids': ids}, headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()['data']
    result = {r['request_id']: r for r in rows}
    assert len(result) == len(rows)
    for row in rows:
        assert set(row) == {'request_id', 'phase', 'actual', 'sequence', 'updated_at', 'result_ready'}
        assert datetime.fromisoformat(row['updated_at']).tzinfo
        assert row['result_ready'] is (row['phase'] == 'confirmed')
    return result


@pytest.mark.parametrize('count,web', [(15, 0), (20, 1), (50, 2)])
async def test_queue_and_recovery_by_employee(api, pool, count, web):
    site = q.TaskLimitService(api.redis)
    user, org = api.actor.user_id, api.actor.org_id
    browser = [await site.check_and_acquire(user, 'website', org) for _ in range(web)]
    ids = [q.accepted(await q.submit(api, f'image-{i}', token='desktop' if i%2 else 'laptop'))
           for i in range(count)]
    assert await recover(api) == ids[::-1]
    before = await status(api, ids, Authorization='Bearer laptop')
    assert set(before) == set(ids)
    assert all(r['phase'] == 'queued' and r['actual'] is None for r in before.values())
    await api.queue.tick()
    assert await q.active(api) == 15 and len(api.orders) == 15-web
    running = await status(api, ids)
    assert sum(r['phase'] == 'running' for r in running.values()) == 15-web
    assert running[ids[0]]['sequence'] > before[ids[0]]['sequence']
    for slot in browser:
        await site.release(user, 'website', org, slot)
    for _ in range(16):
        api.orders.update(dict.fromkeys(api.orders, 'success'))
        await api.queue.tick()
        assert await q.active(api) <= 15
        if not await q.active(api) and len(api.orders) == count:
            break
    assert not await q.active(api)
    final = await status(api, ids, Authorization='Bearer laptop')
    assert len(final) == count
    assert all(r['phase'] == 'confirmed' and r['actual'] == 6 for r in final.values())
    assert final[ids[0]]['sequence'] > running[ids[0]]['sequence']
    assert await status(api, ids) == final
    assert not api.download.called
    assert api.upstream.create_task_once.await_count == count
    assert q.db.balance(pool, api.actor) == 300-count*6


@pytest.mark.parametrize('ids', [[], [str(uuid4()) for _ in range(51)], ['not-a-uuid']])
async def test_batch_rejects_bad_input(api, ids):
    response = await api.http.post(BATCH, json={'request_ids':ids})
    assert response.status_code == 400
    api.upstream.create_task_once.assert_not_called()


async def test_batch_privacy_and_cancellation(api):
    rid = q.accepted(await q.submit(api, 'mine'))
    other = q.accepted(await q.submit(api, 'theirs', token='other'))
    assert set(await status(api, [rid, rid, other, str(uuid4())])) == {rid}
    assert set(await status(api, [rid, other], Authorization='Bearer other')) == {other}
    assert not await status(api, [rid], **{'X-Org-Id': api.other})
    assert await recover(api) == [rid]
    assert await recover(api, Authorization='Bearer other') == [other]
    assert not await recover(api, **{'X-Org-Id': api.other})
    assert (await api.http.post(BATCH, json={'request_ids': [rid], 'recover': True})).status_code == 400
    assert (await api.http.post(q.cancel_path(other), headers={'Authorization':'Bearer other'})).status_code == 200
    first = (await status(api, [rid]))[rid]
    for _ in range(2):
        reply = await api.http.post(q.cancel_path(rid))
        assert reply.status_code == 200
    assert not await recover(api)
    end = (await status(api, [rid]))[rid]
    assert end['phase'] == 'refunded' and end['actual'] == 0
    assert end['sequence'] > first['sequence']
    api.upstream.create_task_once.assert_not_called()


async def test_failure_to_download_is_not_a_new_charge(api, pool, monkeypatch):
    rid = q.accepted(await q.submit(api, 'retry'))
    await api.queue.tick()
    task, = api.orders
    api.orders[task] = 'success'
    await api.recovery.notification(task)
    await api.queue.tick()
    assert (await status(api, [rid]))[rid]['result_ready']
    claim = q.IMAGES+rid
    with monkeypatch.context() as m:
        m.setattr('api.routes.desktop_images._low_memory', lambda: True)
        assert (await api.http.get(claim)).status_code == 503
        api.download.assert_not_called()
    with monkeypatch.context() as m:
        m.setattr(api.download, 'side_effect', lambda req: httpx.Response(502))
        assert (await api.http.get(claim)).status_code == 502
    assert await recover(api) == [rid]
    assert (await api.http.get(claim)).status_code == 200
    assert not await recover(api)
    assert (await status(api, [rid]))[rid]['actual'] == 6
    assert q.db.balance(pool, api.actor) == 294
    api.upstream.create_task_once.assert_awaited_once()


@pytest.mark.parametrize('missed', [True, False])
async def test_callback_coalesces_or_falls_back(api, pool, missed):
    api.images.callback_url = 'https://service.invalid/api/webhook/kie?token=test'
    rid = q.accepted(await q.submit(api, 'callback'))
    await api.queue.tick()
    task, = api.orders
    api.orders[task] = 'success'
    await api.queue.tick()
    api.upstream.query_task.assert_not_called()
    if missed:
        with pool.connection() as c:
            c.execute('UPDATE desktop_inference SET image_due=now() WHERE id=%s', (rid,))
    else:
        assert all(await asyncio.gather(*(api.recovery.notification(task) for _ in range(4))))
    await api.queue.tick()
    assert await api.recovery.notification(task)
    await api.queue.tick()
    api.upstream.query_task.assert_awaited_once()
    assert (await status(api, [rid]))[rid]['actual'] == 6
    assert q.db.balance(pool, api.actor) == 294


async def test_http_claims_reuse_receipt_across_sessions(api, pool, playback_redis_socket):
    from dataclasses import replace
    from redis import Redis
    from api.routes.desktop_auth import RedisDesktopLimit
    from services.desktop_production import QUOTAS

    rid = q.accepted(await q.submit(api, 'office'))
    await api.queue.tick()
    task, = api.orders
    api.orders[task] = 'success'
    await api.recovery.notification(task)
    await api.queue.tick()
    state = api.app.state
    with Redis(unix_socket_path=playback_redis_socket, decode_responses=True) as redis:
        limiter = RedisDesktopLimit(redis, QUOTAS)
        state.desktop_inference = replace(state.desktop_inference, limit=limiter)
        for i in range(30):
            auth = 'Bearer laptop' if i%2 else 'Bearer desktop'
            response = await api.http.get(q.IMAGES+rid, headers={'Authorization': auth})
            assert response.status_code == 200
        denied = await api.http.get(q.IMAGES+rid)
        assert denied.status_code == 429
        assert 1 <= int(denied.headers['Retry-After']) <= 60
        assert redis.zcard('xl:claim:global') == 0
    assert api.download.call_count == 30
    api.upstream.create_task_once.assert_awaited_once()
    assert q.db.balance(pool, api.actor) == 294


async def test_discovery_and_recovery_limit(api, pool):
    models = (await api.http.get('/api/v1/models')).json()['data']
    advertised = dict(async_queue=True, realtime_notification=True, batch_status=True,
                      max_concurrent_tasks=15, image_claim_per_minute=30, image_claim_concurrency=2)
    assert any(m['id'] == q.MODEL for m in models)
    for model in models:
        caps = model['capabilities']
        if caps['type'] == 'image':
            assert advertised.items() <= caps.items()
        else:
            assert not set(advertised).intersection(caps)
    with pool.connection() as c:
        c.execute('UPDATE users SET credits=306 WHERE id=%s', (api.actor.user_id,))
    ids = [q.accepted(await q.submit(api, f'restart-{i}')) for i in range(51)]
    assert await recover(api, Authorization='Bearer laptop') == ids[::-1][:50]
    assert (await status(api, ids[:1]))[ids[0]]['phase'] == 'queued'
    for rid in ids:
        assert (await api.http.post(q.cancel_path(rid))).status_code == 200
    assert not await recover(api)
    for _ in range(3):  # Three pages of terminal Redis slot cleanup, no dispatch.
        await api.queue.tick()
    assert not await api.queue.candidates()
    assert q.db.balance(pool, api.actor) == 306
    api.upstream.create_task_once.assert_not_called()


async def test_disconnect_during_image_send_remains_recoverable(api, pool, playback_redis_socket):
    from dataclasses import replace
    from redis import Redis
    from api.routes.desktop_auth import RedisDesktopLimit
    from services.desktop_production import QUOTAS

    rid = q.accepted(await q.submit(api, 'receive-interrupted'))
    await api.queue.tick()
    task, = api.orders
    api.orders[task] = 'success'
    await api.recovery.notification(task)
    await api.queue.tick()
    state = api.app.state
    path = q.IMAGES + rid
    scope = dict(type='http', method='GET', scheme='https', path=path,
                 server=('local.invalid', 443), client=('127.0.0.1', 5811),
                 query_string=b'', http_version='1.1', headers=[
                     (b'authorization', b'Bearer desktop'), (b'x-org-id', api.actor.org_id.encode())])

    async def receive():
        return dict(type='http.request', body=b'', more_body=False)

    with Redis(unix_socket_path=playback_redis_socket, decode_responses=True) as redis:
        limiter = RedisDesktopLimit(redis, QUOTAS)
        state.desktop_inference = replace(state.desktop_inference, limit=limiter)

        async def disconnect(frame):
            if frame['type'] == 'http.response.start':
                assert frame['status'] == 200
            else:
                assert redis.zcard('xl:claim:global') == 1
                raise BrokenPipeError('synthetic disconnect')

        with pytest.raises(BrokenPipeError):
            await api.app(scope, receive, disconnect)
        assert redis.zcard('xl:claim:global') == 0
        assert await recover(api) == [rid]
        assert (await api.http.get(path)).status_code == 200
        assert not await recover(api)
    api.upstream.create_task_once.assert_awaited_once()
    assert q.db.balance(pool, api.actor) == 294
