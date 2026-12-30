"""XL-01: exercise HTTP and the real desktop ledger + website Redis slot set.

Only synthetic attachments are used. No public provider or storage is contacted.
"""
import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from api.routes.desktop import DesktopServices, mount_desktop
from core.exceptions import TaskQueueFullError
from services.adapters.kie.client import KieClient
from services.adapters.kie.models import CreateTaskResponse
from services.adapters.types import StreamChunk
from services.desktop_catalog import DESKTOP_CHATS, DesktopCatalog
from services.desktop_image_queue import DesktopImageQueue
from services.desktop_images import DesktopImages, PrivateReferences
from services.desktop_ledger import DesktopLedger
from services.task_limit_service import TaskLimitService
from tests import test_desktop_ledger as db
from tests.test_desktop_images import EDIT, FILES, GENERATE, JPEG, PNG, receipt
from tests.test_kie_mcp_playback import playback_redis_socket  # noqa: F401

pool = db.pool
subject = db.subject
RECEIPTS = '/api/desktop/requests/'
IMAGES = '/api/v1/images/'
MODEL = 'everydayai-image-sunburst'
FORM = dict(model=MODEL, prompt='户外产品图，保留参考图顺序', size='1024x1024')
PREFER = {'Prefer': 'respond-async'}


@pytest.fixture
async def api(subject, pool, playback_redis_socket, monkeypatch):
    ledger, actor = subject
    peer, other = str(uuid4()), str(uuid4())
    with pool.connection() as c:
        c.execute('UPDATE users SET credits=300 WHERE id=%s', (actor.user_id,))
        c.execute('INSERT INTO users(id,credits) VALUES (%s,300)', (peer,))
        c.execute('INSERT INTO organizations(id) VALUES (%s)', (other,))
        c.execute('INSERT INTO org_members(org_id,user_id) VALUES (%s,%s),(%s,%s)',
                  (actor.org_id, peer, other, actor.user_id))

    redis = Redis(unix_socket_path=playback_redis_socket, decode_responses=True)
    limiter = TaskLimitService(redis)
    models = Mock(return_value=True)
    catalog = DesktopCatalog(allow=models, chats=DESKTOP_CHATS, async_queue=True)
    chat = Mock()
    monkeypatch.setattr('api.deps.get_task_limit_service', AsyncMock(return_value=limiter))
    upstream = Mock(spec=KieClient)
    orders = {}

    def create(body):
        task = uuid4().hex
        orders[task] = 'waiting'
        return CreateTaskResponse(code=200, msg='ok', data={'taskId': task})

    upstream.create_task_once.side_effect = create
    upstream.query_task.side_effect = lambda task: receipt(orders[task], task)
    bucket = Mock()
    bucket.sign_url.side_effect = lambda method, key, ttl: f'https://input.invalid/{key}?signed=1'
    storage = PrivateReferences(bucket, host='input.invalid', ttl_seconds=120)
    images = DesktopImages(client=upstream, storage=storage, result_hosts={'output.example.com'},
                           wait_seconds=3, poll_seconds=0.01)
    download = Mock(side_effect=lambda req: httpx.Response(
        200, headers={'content-type': 'image/png'}, stream=httpx.ByteStream(PNG)))
    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', lambda **kw: httpx.MockTransport(download))
    queue = DesktopImageQueue(ledger, catalog, images, limiter=limiter)
    sessions = Mock()
    sessions.access.side_effect = lambda token, org: {
        'desktop': actor.user_id, 'laptop': actor.user_id, 'other': peer,
    }[token]
    app = FastAPI()
    mount_desktop(app, DesktopServices(
        sessions=sessions, identity=Mock(), sms=Mock(), wecom=Mock(), chat=chat,
        images=images, catalog=catalog, ledger=ledger, enforce_limit=Mock(), image_queue=queue))
    async with redis, httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
            base_url='https://local.invalid',
            headers={'X-Org-Id': actor.org_id, 'Authorization': 'Bearer desktop'}) as http:
        yield SimpleNamespace(http=http, app=app, chat=chat, queue=queue, actor=actor, other=other, peer=peer,
                              permit=models, upstream=upstream, bucket=bucket, ledger=ledger,
                              limiter=limiter, redis=redis, catalog=catalog, images=images,
                              orders=orders, recovery=app.state.desktop_recovery, download=download)


async def submit(api, key, *, files=None, token='desktop', **params):
    headers = {**PREFER, 'Idempotency-Key': key, 'Authorization': 'Bearer '+token}
    if files:
        return await api.http.post(EDIT, headers=headers, files=files, data=FORM | params)
    return await api.http.post(GENERATE, headers=headers, json=FORM | params)


def accepted(response):
    assert response.status_code == 202, response.text
    result = response.json()
    original = str(UUID(result['request_id']))
    assert result == dict(request_id=original, phase='queued', actual=None)
    assert response.headers['cache-control'] == 'no-store'
    return original


async def lookup(api, key, route=GENERATE):
    return await api.http.get(RECEIPTS+'lookup', headers={
        'Idempotency-Key': key, 'X-Original-Path': route, 'Authorization': 'Bearer laptop'})


async def check(api, request_id, phase, actual=None):
    r = await api.http.get(RECEIPTS+request_id)
    assert r.status_code == 200, r.text
    assert r.json().items() >= dict(request_id=request_id, phase=phase, actual=actual).items()


async def active(api):
    return (await api.limiter.get_active_count(api.actor.user_id, org_id=api.actor.org_id))['global']


async def advance(api, times=3):
    for _ in range(times):
        await api.queue.tick()


async def test_shared_slots_backfill_across_sessions_and_free_claim(api, pool):
    listing = (await api.http.get('/api/v1/models')).json()['data']
    assert next(m for m in listing if m['id'] == MODEL)['capabilities']['async_queue'] is True
    site = TaskLimitService(api.redis)
    actor = api.actor
    website = await site.acquire_image_slot(actor.user_id, 'web-A', str(uuid4()), actor.org_id)
    chat = await site.check_and_acquire(actor.user_id, 'web-B', actor.org_id)
    ids = [accepted(await submit(api, f'job-{i}', token='desktop' if i%2 else 'laptop', n=1))
           for i in range(17)]
    assert len(set(ids)) == 17 and not api.orders
    await advance(api)
    assert await active(api) == 15
    assert len(api.orders) == 13
    with pytest.raises(TaskQueueFullError):
        await site.check_and_acquire(actor.user_id, 'web-C', actor.org_id)
    blocked = await api.http.post('/api/v1/chat/completions', headers={'Idempotency-Key': 'full'},
                                  json=dict(model='xl-chat', messages=[dict(role='user', content='hello')]))
    assert blocked.status_code == 429
    api.chat.open_chat.assert_not_called()
    assert await site.can_start_task(api.peer, 'web-C', actor.org_id)
    await check(api, ids[-1], 'queued')
    await check(api, ids[0], 'running')
    await site.release(actor.user_id, 'web-B', actor.org_id, chat)
    await advance(api)
    assert await active(api) == 15 and len(api.orders) == 14
    api.orders[next(iter(api.orders))] = 'success'
    await advance(api)
    assert await active(api) == 15 and len(api.orders) == 15
    await site.release(actor.user_id, 'web-A', actor.org_id, website)
    for _ in range(3):
        api.orders.update(dict.fromkeys(api.orders, 'success'))
        await advance(api)
    assert await active(api) == 0 and len(api.orders) == 17
    for request_id in ids:
        await check(api, request_id, 'confirmed', 6)
    assert not api.download.called
    for _ in range(2):
        image = await api.http.get(IMAGES+ids[0])
        assert image.status_code == 200, image.text
        assert base64.b64decode(image.json()['data'][0]['b64_json']) == PNG
    assert api.upstream.create_task_once.await_count == 17
    assert db.balance(pool, actor) == 300-17*6
    with pool.connection() as c:
        assert c.execute('SELECT count(DISTINCT related_id),sum(change_amount) FROM credits_history '
                         'WHERE user_id=%s', (actor.user_id,)).fetchone() == (17, -102)


def cancel_path(rid):
    return RECEIPTS+rid+'/cancel'


async def test_cancel_owner_only_empty_body_and_idempotent_refund(api, pool):
    rid = accepted(await submit(api, 'cancel'))
    path = cancel_path(rid)
    for headers in ({'Authorization': 'Bearer other'}, {'X-Org-Id': api.other}):
        assert (await api.http.post(path, headers=headers)).status_code in (403, 404)
        assert (await api.http.get(RECEIPTS+rid, headers=headers)).status_code in (403, 404)
    assert (await api.http.post(path, json={})).status_code == 400
    await check(api, rid, 'queued')
    assert db.balance(pool, api.actor) == 294
    for response in await asyncio.gather(*(api.http.post(path) for _ in range(4))):
        assert response.status_code == 200
        assert response.json()['request_id'] == rid
        assert response.json()['phase'] in ('refunded', 'released')
        assert response.json()['actual'] == 0
    await advance(api)
    assert not api.orders and await active(api) == 0
    assert db.balance(pool, api.actor) == 300
    assert (await lookup(api, 'cancel')).json()['actual'] == 0


async def test_worker_race_with_cancel_has_one_winner(api, pool):
    rid = accepted(await submit(api, 'race'))
    cancel, _ = await asyncio.gather(api.http.post(cancel_path(rid)), api.queue.tick())
    await advance(api)
    if cancel.status_code == 200:
        assert not api.orders and cancel.json()['actual'] == 0
    else:
        assert cancel.status_code == 409 and cancel.json()['error']['code'] == 'task_already_running'
        task, = api.orders
        api.orders[task] = 'fail'
        await advance(api)
    assert db.balance(pool, api.actor) == 300
    assert await active(api) == 0


async def test_edit_ordered_references_concurrent_key_and_restart(api, pool):
    key = 'ordered-edit'
    results = await asyncio.gather(*(submit(api, key, files=FILES) for _ in range(2)))
    first = next(r for r in results if r.status_code == 202)
    rid = accepted(first)
    for r in results:
        assert r.status_code in (202, 409) and r.json()['request_id'] == rid
    assert db.balance(pool, api.actor) == 294
    assert not api.orders
    conflict = await submit(api, key, files=FILES[::-1])
    assert conflict.status_code == 409 and conflict.json()['error']['code'] == 'idempotency_conflict'
    before = await lookup(api, key, EDIT)
    assert before.json()['request_id'] == rid and before.json()['phase'] == 'queued'
    assert before.json()['actual'] is None
    assert (await lookup(api, key)).status_code == 404
    prefix = 'desktop-input/'+UUID(rid).hex+'/'
    uploads = [call.args for call in api.bucket.put_object.call_args_list if call.args[0].startswith(prefix)]
    assert [args[1] for args in uploads] == [PNG, JPEG]
    keys = [args[0] for args in uploads]
    assert not set(keys).intersection(call.args[0] for call in api.bucket.delete_object.call_args_list)
    # A new worker discovers the pending job from durable state, not process memory.
    api.queue = DesktopImageQueue(DesktopLedger(pool, price_version='test'), api.catalog,
                                  api.images, limiter=TaskLimitService(api.redis))
    await advance(api)
    await check(api, rid, 'running')
    task, = api.orders
    prepared = api.upstream.create_task_once.await_args.args[0]
    assert prepared.input['prompt'] == FORM['prompt']
    assert prepared.input['input_urls'] == [f'https://input.invalid/{k}?signed=1' for k in keys]
    cancel = await api.http.post(cancel_path(rid))
    assert cancel.status_code == 409 and cancel.json()['error']['code'] == 'task_already_running'
    second = DesktopImageQueue(DesktopLedger(pool, price_version='test'), api.catalog,
                               api.images, limiter=TaskLimitService(api.redis))
    await asyncio.gather(second.tick(), api.queue.tick())
    api.orders[task] = 'success'
    await asyncio.gather(second.tick(), api.queue.tick())
    await advance(api)
    await check(api, rid, 'confirmed', 6)
    assert db.balance(pool, api.actor) == 294
    assert await active(api) == 0
    assert api.upstream.create_task_once.await_count == 1
    after = await lookup(api, key, EDIT)
    assert after.json()['request_id'] == rid and after.json()['actual'] == 6
    done = await api.http.post(cancel_path(rid))
    assert done.status_code == 200 and done.json()['phase'] == 'confirmed' and done.json()['actual'] == 6


async def test_lost_response_and_provider_failure(api, pool):
    key = 'connection-dropped'
    # Deliver request fully, then drop the first response before any client header is seen.
    async def drop(scope, receive, send):
        async def disconnect(message):
            assert message['type'] == 'http.response.start' and message['status'] == 202
            raise ConnectionResetError
        await api.app(scope, receive, disconnect)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=drop),
                                base_url=api.http.base_url, headers=api.http.headers) as client:
        with pytest.raises(ConnectionResetError):
            await client.post(GENERATE, json=FORM, headers={**PREFER, 'Idempotency-Key': key})
    original = (await lookup(api, key)).json()
    rid = original['request_id']
    assert original['phase'] == 'queued' and original['actual'] is None
    await advance(api)
    task, = api.orders
    running = (await lookup(api, key)).json()
    assert running['phase'] == 'running' and running['actual'] is None
    api.orders[task] = 'fail'
    await advance(api)
    await check(api, rid, 'refunded', 0)
    replay = await submit(api, key)
    assert replay.json()['request_id'] == rid
    await advance(api)
    assert await active(api) == 0
    assert len(api.orders) == 1 and db.balance(pool, api.actor) == 300


async def test_low_memory_and_invalid_input_no_reservation(api, pool, monkeypatch):
    for n in [0, 2, True]:
        assert (await submit(api, 'invalid', n=n)).status_code == 400
    api.permit.return_value = False
    assert (await submit(api, 'denied')).status_code == 403
    api.permit.return_value = True
    monkeypatch.setattr('api.routes.desktop_images._low_memory', lambda: True)
    rejected = await submit(api, 'oom', files=FILES)
    assert rejected.status_code == 503 and rejected.json()['error']['code'] == 'image_capacity'
    assert not api.bucket.put_object.called and not api.orders
    assert db.balance(pool, api.actor) == 300


async def test_queued_access_revoked_before_dispatch(api, pool):
    rid = accepted(await submit(api, 'revoke'))
    api.permit.return_value = False
    await advance(api)
    assert not api.orders and db.balance(pool, api.actor) == 300
    assert await active(api) == 0
    api.permit.return_value = True
    await check(api, rid, 'refunded', 0)


async def test_old_sync_client_response_is_still_base64(api, pool):
    async def worker():
        while True:
            await api.queue.tick()
            api.orders.update(dict.fromkeys(api.orders, 'success'))
            await asyncio.sleep(.01)
    task = asyncio.create_task(worker())
    try:
        async with asyncio.timeout(8):
            response = await api.http.post(GENERATE, json=FORM, headers={'Idempotency-Key': 'old'})
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()['data'][0]['b64_json']) == PNG
    assert len(api.orders) == 1 and db.balance(pool, api.actor) == 294


async def test_sse_holds_last_website_slot_until_reply_then_pumps_image(api):
    user, org = api.actor.user_id, api.actor.org_id
    site = TaskLimitService(api.redis)
    occupied = [await site.check_and_acquire(user, 'web', org) for _ in range(14)]
    entering, finish = asyncio.Event(), asyncio.Event()

    async def stream(**kwargs):
        yield StreamChunk(content='ok')
        entering.set()
        await finish.wait()
        yield StreamChunk(finish_reason='stop', prompt_tokens=50, completion_tokens=2)

    api.chat.open_chat.return_value = SimpleNamespace(
        model_id=DESKTOP_CHATS[0].model_id, stream_chat=stream, close=AsyncMock())
    question = dict(model='xl-chat', stream=True, messages=[dict(role='user', content='ok')])
    response = asyncio.create_task(api.http.post(
        '/api/v1/chat/completions', json=question, headers={'Idempotency-Key': 'sse'}))
    try:
        await asyncio.wait_for(entering.wait(), 3)
        assert await active(api) == 15
        rid = accepted(await submit(api, 'behind-sse', token='laptop'))
        await advance(api)
        assert not api.orders
        await check(api, rid, 'queued')
    finally:
        finish.set()
        result = await response
    assert '[DONE]' in result.text and await active(api) == 14
    await advance(api)
    await check(api, rid, 'running')
    task, = api.orders
    api.orders[task] = 'success'
    await advance(api)
    await check(api, rid, 'confirmed', 6)
    for slot in occupied:
        await site.release(user, 'web', org, slot)
    assert await active(api) == 0


@pytest.mark.parametrize('reason', ['insufficient', 'invalidated', 'non-image'])
async def test_only_owned_authorized_queued_images_can_be_cancelled(api, pool, reason):
    if reason == 'insufficient':
        with pool.connection() as conn:
            conn.execute('UPDATE users SET credits=5 WHERE id=%s', (api.actor.user_id,))
        assert (await submit(api, reason, files=FILES)).status_code == 402
        assert (await lookup(api, reason, EDIT)).status_code == 404
        assert db.balance(pool, api.actor) == 5
    elif reason == 'invalidated':
        rid = accepted(await submit(api, reason))
        with pool.connection() as conn:
            conn.execute("UPDATE org_members SET status='disabled' WHERE user_id=%s", (api.actor.user_id,))
        assert (await api.http.post(cancel_path(rid))).status_code == 403
        await advance(api)
        assert db.balance(pool, api.actor) == 300
    else:
        db.reserve(api.ledger, api.actor)
        assert (await api.http.post(cancel_path(api.actor.request_id))).status_code == 404
        assert db.balance(pool, api.actor) == 292
        assert api.ledger.release_unsubmitted(api.actor)
    assert not api.orders


@pytest.mark.parametrize('status', [400, 502, 503])
async def test_provider_rejection_vs_ambiguous_acceptance(api, pool, status):
    from services.adapters.kie.client import KieAPIError
    api.upstream.create_task_once.side_effect = KieAPIError('simulated', status_code=status)
    rid = accepted(await submit(api, 'error'))
    await advance(api)
    if status == 400:
        await check(api, rid, 'refunded', 0)
        assert db.balance(pool, api.actor) == 300
    else:
        # Lost acceptance is not evidence of failure. No replay even after restart.
        api.queue = DesktopImageQueue(DesktopLedger(pool, price_version='test'), api.catalog,
                                      api.images, limiter=TaskLimitService(api.redis))
        await advance(api)
        await check(api, rid, 'running')
        assert (await api.http.post(cancel_path(rid))).status_code == 409
        assert (await submit(api, 'error')).json() == dict(request_id=rid, phase='running', actual=None)
        assert db.balance(pool, api.actor) == 294
        assert await active(api) == 1
        # A matched receipt reconciles the isolated hold without a second submit.
        original = db.Principal(api.actor.org_id, api.actor.user_id, rid)
        provider_id = uuid4().hex
        api.ledger.accepted(original, provider_id)
        api.orders[provider_id] = 'success'
        await advance(api)
        await check(api, rid, 'confirmed', 6)
    assert api.upstream.create_task_once.await_count == 1 and await active(api) == 0


async def test_lease_loss_and_queue_deadline_are_checked_at_dispatch(api, pool):
    from services.desktop_inference import InferenceError, Principal

    rid = accepted(await submit(api, 'lease-fencing'))
    actor = Principal(api.actor.org_id, api.actor.user_id, rid)
    row = api.queue._claim(actor)
    first = row['image_claim']
    ledger = api.ledger
    assert ledger.renew_image_claim(actor, first) == 'ok'
    with ledger._cursor(actor) as cur:
        cur.execute('UPDATE desktop_inference SET image_due=now() WHERE id=%s', (rid,))
    assert ledger.renew_image_claim(actor, first) == 'expired'
    with pytest.raises(InferenceError) as expired:
        ledger.dispatch(actor, claim=first)
    assert expired.value.code == 'image_claim_expired'
    second = api.queue._claim(actor)['image_claim']
    assert ledger.renew_image_claim(actor, first) == 'lost'
    assert not ledger.release_unsubmitted(actor, claim=first)
    assert ledger.renew_image_claim(actor, second) == 'ok'
    with ledger._cursor(actor) as cur:
        cur.execute("UPDATE desktop_inference SET created_at=now()-interval '2 hours' WHERE id=%s", (rid,))
    assert ledger.renew_image_claim(actor, second) == 'timeout'
    with pytest.raises(InferenceError) as timed_out:
        ledger.dispatch(actor, claim=second)
    assert timed_out.value.code == 'image_queue_timeout'
    assert ledger.release_unsubmitted(actor, claim=second)
    await check(api, rid, 'refunded', 0)
    assert db.balance(pool, actor) == 300
    api.upstream.create_task_once.assert_not_called()
