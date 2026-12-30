"""XL-01: one order from workspace input through queue, WS, claim and archive.
Real disposable SQL, Redis and employee directories; no provider or OSS network.
"""
import asyncio
import base64
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI

from api.routes.desktop import DesktopServices, mount_desktop
from api.routes.file_browse import list_workspace
from core.config import get_settings
from core.local_db import RpcCaller
from services.desktop_workspace import DesktopWorkspace, Registry
from tests import test_desktop_image_queue as q
from tests import test_desktop_image_ws as ws
from tests import test_desktop_workspace_acceptance as assets

pool = q.pool
subject = q.subject
playback_redis_socket = q.playback_redis_socket
queue_api = q.api
tables = assets.tables
live = ws.live


@pytest.fixture
async def api(queue_api, pool, tmp_path, monkeypatch, tables):
    api = queue_api
    settings = get_settings().model_copy(update=dict(
        file_workspace_enabled=True, file_workspace_root=str(tmp_path), oss_cdn_domain='cdn.invalid'))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts', lambda: {'cdn.invalid'})
    api.oss = AsyncMock()
    api.oss.sync_workspace_file.side_effect = lambda _, key, *, private: 'https://cdn.invalid/workspace/' + key
    api.staged = {}

    def stage(key, filename, headers):
        assert headers['x-oss-object-acl'] == 'private'
        api.staged[key] = Path(filename).read_bytes()

    api.bucket.put_object_from_file.side_effect = stage
    registry = Registry(SimpleNamespace(pool=pool, rpc=partial(RpcCaller, pool)))
    api.workspace = DesktopWorkspace(tmp_path, registry, api.oss, api.images.storage)
    api.ledger.archive_outputs = True
    sessions = api.app.state.desktop_inference.sessions
    sessions.enabled_orgs = (api.actor.org_id,)
    api.app = FastAPI()
    api.queue = worker(api)
    mount_desktop(api.app, DesktopServices(
        sessions=sessions, identity=Mock(), sms=Mock(), wecom=Mock(), chat=api.chat,
        images=api.images, catalog=api.catalog, ledger=api.ledger, enforce_limit=Mock(),
        image_queue=api.queue, workspace=api.workspace))
    api.recovery = api.app.state.desktop_recovery
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app),
                                 base_url='https://local.invalid', headers=api.http.headers) as client:
        api.http = client
        ids = []
        for key, data, mime in [('one.png', q.PNG, 'image/png'), ('two.jpg', q.JPEG, 'image/jpeg')]:
            res = await client.post(assets.UPLOAD, files={'file': (key, data, mime)},
                                    headers={'Idempotency-Key': key})
            assert res.status_code == 200, res.text
            ids.append(res.json()['asset_id'])
        api.refs = [*ids, ids[0]]
        yield api


def worker(api):
    return q.DesktopImageQueue(api.ledger, api.catalog, api.images,
                               limiter=api.limiter, workspace=api.workspace)


async def submit(api, refs=None, **headers):
    return await api.http.post(q.EDIT, json=dict(q.FORM, n=1, image_asset_ids=refs or api.refs),
                               headers={**q.PREFER, 'Idempotency-Key': 'sample', **headers})


async def test_one_order_from_website_backpressure_to_paid_result_and_free_archive(live, pool):
    api = live
    user, org = api.actor.user_id, api.actor.org_id
    site = q.TaskLimitService(api.redis)
    slots = [await site.check_and_acquire(user, f'site{i}', org) for i in range(15)]
    rid = q.accepted(await submit(api))
    assert rid == q.accepted(await submit(api, Authorization='Bearer laptop'))
    assert (await submit(api, [api.refs[1], *api.refs[::2]])).status_code == 409
    await api.queue.tick()
    assert not api.orders and not api.bucket.sign_url.called and not api.staged
    with api.ledger._cursor(api.actor) as cur:
        cur.execute('SELECT image_input::text AS body FROM desktop_inference WHERE id=%s', (rid,))
        body = cur.fetchone()['body']
        assert all(ref in body for ref in api.refs) and 'https:' not in body
    assert q.db.balance(pool, api.actor) == 294
    ticket = await ws.issue(api, ws.login(api, user))
    async with ws.connection(api, ticket) as device:
        assert (await device.receive())['type'] == 'websocket.accept'
        assert await device.subscribe(rid) == [rid]
        ws.assert_update(await device.event(), rid, 'queued', 1)
        await site.release(user, 'site14', org, slots.pop())
        api.queue = worker(api)
        await asyncio.gather(api.queue.tick(), worker(api).tick())
        ws.assert_update(await device.event(), rid, 'running', 2)
        assert await q.active(api) == 15
        urls = api.upstream.create_task_once.await_args.args[0].input['input_urls']
        assert [api.staged[urlsplit(url).path[1:]] for url in urls] == [q.PNG, q.JPEG, q.PNG]
        assert all(urlsplit(url).query for url in urls)
        task, = api.orders
        api.orders[task] = 'success'
        await api.recovery.notification(task)
        await api.queue.tick()
        ws.assert_update(await device.event(), rid, 'confirmed', 3)
    for i, slot in enumerate(slots):
        await site.release(user, f'site{i}', org, slot)
    assert await q.active(api) == 0
    assert not api.download.called
    archive = api.recovery.archive
    sync = api.oss.sync_workspace_file
    healthy = sync.side_effect
    sync.side_effect = OSError('storage down')
    assert await archive.step()
    for _ in range(2):
        res = await api.http.get(q.IMAGES + rid)
        assert res.status_code == 200 and base64.b64decode(res.json()['data'][0]['b64_json']) == q.PNG
    assert len((await api.http.get(assets.ASSETS)).json()['data']) == 2
    sync.side_effect = healthy
    with api.ledger._cursor(api.actor) as cur:
        cur.execute('UPDATE desktop_inference SET archive_due_at=now() WHERE id=%s', (rid,))
    assert await archive.step() and not await archive.step()
    listing = await list_workspace(api.actor, None, '下载')
    rows = (await api.http.get(assets.ASSETS)).json()['data']
    assert len(rows) == 3 and len(listing.items) == 1
    assert listing.items[0].name in {row['name'] for row in rows}
    assert (await q.lookup(api, 'sample', q.EDIT)).json()['request_id'] == rid
    api.upstream.create_task_once.assert_awaited_once()
    assert q.db.balance(pool, api.actor) == 294


@pytest.mark.parametrize('mode', ['deleted', 'model', 'cancel'])
async def test_workspace_job_terminated_before_dispatch(api, pool, mode):
    rid = q.accepted(await submit(api))
    if mode == 'deleted':
        with pool.connection() as conn:
            conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (api.refs[1],))
    elif mode == 'model':
        api.permit.return_value = False
    else:
        assert (await api.http.post(q.cancel_path(rid))).json()['actual'] == 0
    await q.advance(api)
    await q.check(api, rid, 'refunded', 0)
    assert await q.active(api) == 0 and not await api.recovery.archive.step()
    assert not api.orders and q.db.balance(pool, api.actor) == 300
    api.upstream.create_task_once.assert_not_called()


async def test_transient_workspace_outage_releases_slot_then_restarts(api, pool, monkeypatch):
    rid = q.accepted(await submit(api))
    with monkeypatch.context() as patch:
        patch.setattr(api.workspace, 'available', lambda: False)
        await api.queue.tick()
        await q.check(api, rid, 'queued')
        assert not api.orders and await q.active(api) == 0
    await worker(api).tick()
    await q.check(api, rid, 'running')
    assert q.db.balance(pool, api.actor) == 294
    api.upstream.create_task_once.assert_awaited_once()
    task, = api.orders
    api.orders[task] = 'fail'
    await api.queue.tick()
    await q.check(api, rid, 'refunded', 0)
    assert not await api.recovery.archive.step() and await q.active(api) == 0
    assert q.db.balance(pool, api.actor) == 300


@pytest.mark.parametrize('reason', ['cancel', 'removed', 'deleted'])
async def test_queued_edit_rechecks_after_signing(api, pool, monkeypatch, reason):
    rid = q.accepted(await submit(api))
    issued, resume = asyncio.Event(), asyncio.Event()
    actual_resolve = api.workspace.resolve

    async def paused(*args, **kwargs):
        url = await actual_resolve(*args, **kwargs)
        if args[1] == api.refs[1]:
            issued.set()
            await resume.wait()
        return url

    monkeypatch.setattr(api.workspace, 'resolve', paused)
    task = asyncio.create_task(api.queue.tick())
    try:
        await asyncio.wait_for(issued.wait(), timeout=3)
        if reason == 'cancel':
            cancel = await api.http.post(q.cancel_path(rid))
            assert cancel.status_code == 200 and cancel.json()['actual'] == 0
        elif reason == 'removed':
            with pool.connection() as c:
                c.execute("UPDATE org_members SET status='removed' WHERE user_id=%s AND org_id=%s",
                          (api.actor.user_id, api.actor.org_id))
        else:
            with pool.connection() as c:
                c.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (api.refs[0],))
    finally:
        resume.set()
        await task
    with api.ledger._cursor(api.actor) as cur:
        cur.execute('SELECT phase,actual FROM desktop_inference WHERE id=%s', (rid,))
        assert cur.fetchone() == {'phase': 'refunded', 'actual': 0}
    assert await q.active(api) == 0
    assert q.db.balance(pool, api.actor) == 300
    assert not api.orders and not await api.recovery.archive.step()


async def test_asset_swap_and_wrong_owner_never_pay(api, pool):
    for headers in ({'X-Org-Id': api.other}, {'Authorization': 'Bearer other'}):
        rejected = await submit(api, **headers)
        assert rejected.status_code == 404
    assert q.db.balance(pool, api.actor) == 300
    rid = q.accepted(await submit(api))
    row, = api.workspace.registry.query(api.actor, asset_id=api.refs[0])
    path = api.workspace.base / 'org' / api.actor.org_id / api.actor.user_id / row['storage_key']
    path.write_bytes(q.JPEG)
    await api.queue.tick()
    await q.check(api, rid, 'refunded', 0)
    assert not api.staged and not api.orders
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 300


@pytest.mark.parametrize('changed', [False, True])
async def test_unindexed_old_asset_replaced_by_another_same_size_jpeg(api, pool, changed):
    from tests.test_desktop_images import picture

    second = api.refs[1]
    with pool.connection() as conn:
        conn.execute('UPDATE user_assets SET content_sha256=NULL WHERE id=%s', (second,))
    row, = api.workspace.registry.query(api.actor, asset_id=second)
    assert row['content_sha256'] is None
    path = api.workspace.base / 'org' / api.actor.org_id / api.actor.user_id / row['storage_key']
    original = path.read_bytes()
    replacement = picture('JPEG', 'blue')
    assert original != replacement and len(original) == len(replacement) == row['size']
    rid = q.accepted(await submit(api))
    if changed:
        path.write_bytes(replacement)
    await worker(api).tick()
    if not changed:
        api.upstream.create_task_once.assert_awaited_once()
        task, = api.orders
        api.orders[task] = 'success'
        await worker(api).tick()
        await q.check(api, rid, 'confirmed', 6)
        assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 294
        assert await api.recovery.archive.step()
        return
    api.upstream.create_task_once.assert_not_called()
    await q.check(api, rid, 'refunded', 0)
    assert await q.active(api) == 0 and q.db.balance(pool, api.actor) == 300
    assert not await api.recovery.archive.step()
