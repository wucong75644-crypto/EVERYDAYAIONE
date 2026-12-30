"""Bounded image dispatch, crash recovery and resource pressure on isolated stores."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

from core.config import settings
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from tests import test_desktop_image_queue as cases

api = cases.api
pool = cases.pool
subject = cases.subject
playback_redis_socket = cases.playback_redis_socket


async def test_website_discovery_dispatches_desktop_and_releases_on_success(api, monkeypatch):
    scheduler = ChatImageLifecycle(Mock(), settings)
    scheduler.desktop_queue = api.queue
    scheduler.reconcile_terminal_slots = AsyncMock()
    scheduler.db.table.return_value.select.return_value.execute.return_value.data = []
    scoped = Mock()
    scoped.return_value.rpc.return_value.execute.return_value.data = []
    monkeypatch.setattr('services.handlers.chat_image_lifecycle.ScopedDatabaseClient', scoped)
    rid = cases.accepted(await cases.submit(api, 'linked'))

    async def scan():
        await scheduler.scan()
        await asyncio.gather(*scheduler._work.jobs.values())

    try:
        monkeypatch.setattr('services.desktop_image_queue.low_memory', lambda: True)
        await scan()
        assert not api.orders
        await cases.check(api, rid, 'queued')
        monkeypatch.setattr('services.desktop_image_queue.low_memory', lambda: False)
        await scan()
        await cases.check(api, rid, 'running')
        assert await cases.active(api) == 1
        task, = api.orders
        api.orders[task] = 'success'
        monkeypatch.setattr('services.desktop_image_queue.low_memory', lambda: True)
        await scan()
        await cases.check(api, rid, 'confirmed', 6)
        assert not await cases.active(api)
    finally:
        await scheduler.close()


async def test_redis_reset_cannot_admit_16th_and_expired_claim_does_not_resubmit(api):
    jobs = [cases.accepted(await cases.submit(api, str(n))) for n in range(16)]
    await api.queue.tick()
    assert len(api.orders) == 15
    await api.redis.flushdb()
    queued = replace(api.actor, request_id=jobs[-1])
    await api.queue.advance(queued)
    assert len(api.orders) == 15
    await api.queue.tick()
    assert await cases.active(api) == 15
    api.orders.update(dict.fromkeys(api.orders, 'success'))
    await cases.advance(api)
    assert len(api.orders) == 16 and await cases.active(api) == 1
    api.orders.update(dict.fromkeys(api.orders, 'success'))
    await cases.advance(api)
    assert not await cases.active(api)


async def test_crash_between_slot_and_dispatch(api):
    rid = cases.accepted(await cases.submit(api, 'leased'))
    actor = replace(api.actor, request_id=rid)
    row = api.queue._claim(actor)
    await api.limiter.acquire_image_slot(actor.user_id, 'desktop', rid, actor.org_id)
    with api.ledger._cursor(actor) as cur:
        cur.execute("UPDATE desktop_inference SET image_due=now()-interval '1 second' WHERE id=%s", (rid,))
    await api.queue.tick()
    import pytest
    from services.desktop_inference import InferenceError
    with pytest.raises(InferenceError):
        await api.queue._advance(actor, row, api.limiter)
    assert len(api.orders) == 1
    task, = api.orders
    api.orders[task] = 'success'
    await cases.advance(api)
    await cases.check(api, rid, 'confirmed', 6)
    assert not await cases.active(api)


async def test_dead_chat_lease_reclaimed_while_worker_keeps_shared_set_alive(api):
    site = cases.TaskLimitService(api.redis)
    user, org = api.actor.user_id, api.actor.org_id
    web = [await site.check_and_acquire(user, 'web', org) for _ in range(14)]
    chat = await site.check_and_acquire(user, 'desktop-chat', org)
    args = (user, 'desktop-chat', org, chat)
    assert await site.renew_desktop_chat(*args)
    rid = cases.accepted(await cases.submit(api, 'after-crash'))
    await api.queue.tick()
    assert not api.orders
    # Simulate worker loss and expiry of just the chat lease.
    await api.redis.zadd('xl:lease:' + site._global_key(user, org), {chat: 1})
    await api.queue.tick()
    assert await cases.active(api) == 15
    assert not await site.renew_desktop_chat(*args)
    await cases.check(api, rid, 'running')
    for slot in web:
        await site.release(user, 'web', org, slot)
    assert await cases.active(api) == 1
