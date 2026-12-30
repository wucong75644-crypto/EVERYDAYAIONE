"""Order ownership at the seam between the image queue and workspace signing."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

from services.desktop_inference import InferenceError
from tests import test_desktop_image_queue as q
from tests.test_kie_mcp_playback import playback_redis_socket  # noqa: F401

api, pool, subject = q.api, q.pool, q.subject


def attach(api):
    service = AsyncMock()
    service.validate_edit.return_value = 'a' * 64
    service.resolve.return_value = 'https://input.invalid/object?signature=test'
    api.app.state.desktop_workspace = api.queue.workspace = service
    return service


async def edit(api, *, wait=False):
    return await api.http.post(q.EDIT, headers={'Idempotency-Key': 'asset-job', **({} if wait else q.PREFER)},
                               json=dict(q.FORM, image_asset_ids=[str(uuid4())]))


async def test_no_prefer_waits_for_same_workspace_order(api, pool):
    workspace = attach(api)
    result = asyncio.create_task(edit(api, wait=True))
    async with asyncio.timeout(4):
        while not result.done() and not api.orders:
            await api.queue.tick()
            await asyncio.sleep(0.01)
        task, = api.orders
        api.orders[task] = 'success'
        await api.queue.tick()
        response = await result
    assert response.status_code == 200 and response.json()['data'][0]['b64_json']
    workspace.resolve.assert_awaited_once()
    api.upstream.create_task_once.assert_awaited_once()
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 294


async def test_revoked_between_signing_and_dispatch(api, pool):
    workspace = attach(api)
    rid = q.accepted(await edit(api))
    workspace.check.side_effect = InferenceError(404, 'asset_not_found', 'removed')
    await api.queue.tick()
    await q.check(api, rid, 'refunded', 0)
    workspace.resolve.assert_awaited_once()
    api.upstream.create_task_once.assert_not_called()
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 300


async def test_expired_signer_does_not_release_replacement_workers_slot(api, pool):
    workspace = attach(api)
    rid = q.accepted(await edit(api))
    started, resume = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kw):
        started.set()
        await resume.wait()
        raise InferenceError(503, 'media_capacity', 'busy')

    workspace.resolve.side_effect = blocked
    stale = asyncio.create_task(api.queue.tick())
    try:
        await asyncio.wait_for(started.wait(), 2)
        with api.ledger._cursor(api.actor) as cur:
            cur.execute('UPDATE desktop_inference SET image_due=now() WHERE id=%s', (rid,))
        workspace.resolve.side_effect = None
        await api.queue.tick()
        await q.check(api, rid, 'running')
    finally:
        resume.set()
        await stale
    assert await q.active(api) == 1
    task, = api.orders
    api.orders[task] = 'success'
    await api.queue.tick()
    await q.check(api, rid, 'confirmed', 6)
    api.upstream.create_task_once.assert_awaited_once()
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 294


async def test_expired_lease_before_dispatch_requeues_same_order(api, pool):
    workspace = attach(api)
    rid = q.accepted(await edit(api))

    async def slow(*args, **kwargs):
        with api.ledger._cursor(api.actor) as cur:
            cur.execute("UPDATE desktop_inference SET image_due=now()-interval '1 second' WHERE id=%s", (rid,))
        return workspace.resolve.return_value

    workspace.resolve.side_effect = slow
    await api.queue.tick()
    await q.check(api, rid, 'queued')
    api.upstream.create_task_once.assert_not_called()
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 294
    workspace.resolve.side_effect = None
    await api.queue.tick()
    await q.check(api, rid, 'running')
    api.upstream.create_task_once.assert_awaited_once()
    task, = api.orders
    api.orders[task] = 'success'
    await api.queue.tick()
    await q.check(api, rid, 'confirmed', 6)
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 294


async def test_renew_between_assets_does_not_extend_total_wait(api, pool):
    workspace = attach(api)
    ids = [str(uuid4()) for _ in range(3)]
    rid = q.accepted(await api.http.post(q.EDIT, headers={'Idempotency-Key': 'renew', **q.PREFER},
                                         json=dict(q.FORM, image_asset_ids=ids)))
    times = []

    async def age(actor, aid, *args, **kwargs):
        with api.ledger._cursor(api.actor) as cur:
            cur.execute("SELECT image_due>now()+interval '5 seconds' AS renewed FROM desktop_inference WHERE id=%s",
                        (rid,))
            times.append((aid, cur.fetchone()['renewed']))
            if aid == ids[0]:
                cur.execute("UPDATE desktop_inference SET image_due=now()+interval '2 seconds' WHERE id=%s", (rid,))
            else:
                cur.execute("UPDATE desktop_inference SET created_at=now()-interval '1 day' WHERE id=%s", (rid,))
        return workspace.resolve.return_value

    workspace.resolve.side_effect = age
    await api.queue.tick()
    assert times == [(ids[0], True), (ids[1], True)]
    await q.check(api, rid, 'refunded', 0)
    api.upstream.create_task_once.assert_not_called()
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 300
