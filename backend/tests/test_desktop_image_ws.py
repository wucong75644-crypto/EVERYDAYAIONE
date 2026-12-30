"""Real ASGI sockets, single-use tickets and a disposable Redis broadcast channel."""
import asyncio
from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from redis import Redis
from redis.asyncio import Redis as AsyncRedis

from api.routes import ws
from services import ws_ticket
from services.desktop_sessions import DesktopSessions
from services.websocket_manager import WebSocketManager
from tests import test_desktop_image_queue as q
from tests import test_desktop_sessions as auth

api = q.api
pool = q.pool
subject = q.subject
playback_redis_socket = q.playback_redis_socket
TICKET = '/api/desktop/ws-ticket'


class Device:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.outbound = asyncio.Queue()

    async def send(self, **body):
        await self.inbound.put(dict(type='websocket.receive', text=json.dumps(body)))

    async def receive(self):
        return await asyncio.wait_for(self.outbound.get(), 3)

    async def event(self):
        msg = await self.receive()
        assert msg['type'] == 'websocket.send', msg['type']
        return json.loads(msg['text'])

    async def subscribe(self, *ids):
        await self.send(type='desktop.image.subscribe', request_ids=list(ids))
        ack = await self.event()
        assert ack['type'] == 'desktop.image.subscribed'
        return ack['request_ids']


@asynccontextmanager
async def connection(api, ticket):
    client = Device()
    scope = dict(type='websocket', scheme='wss', path='/api/ws', headers=[],
                 client=('127.0.0.1', 1123), server=('local.invalid',443),
                 query_string=urlencode({'ticket':ticket}).encode())
    await client.inbound.put(dict(type='websocket.connect'))
    task = asyncio.create_task(api.app(scope, client.inbound.get, client.outbound.put))
    try:
        yield client
    finally:
        await client.inbound.put(dict(type='websocket.disconnect', code=1000))
        await asyncio.wait_for(task, 3)


def login(api, user):
    org = api.actor.org_id
    attempt, secret = auth.start(api.sessions, org_id=org)
    api.sessions.verified(attempt, method='wecom_qr', org_id=org, user_id=user)
    return auth.exchange(api.sessions, attempt, api.sessions.result(attempt, secret)['code'])


async def issue(api, session):
    response = await api.http.post(TICKET, headers={'Authorization':'Bearer '+session['access_token']})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['expires_in'] == 60
    assert payload['ticket'].startswith('xl.')
    assert session['access_token'] not in response.text
    return payload['ticket']


@pytest.fixture
async def live(api, monkeypatch, playback_redis_socket):
    api.app.include_router(ws.router, prefix='/api')
    api.manager = WebSocketManager()
    monkeypatch.setattr(ws, 'ws_manager', api.manager)
    monkeypatch.setattr(ws_ticket, 'get_redis', AsyncMock(return_value=api.redis))
    redis = Redis(unix_socket_path=playback_redis_socket, decode_responses=True)
    api.ledger.redis = redis
    api.sessions = DesktopSessions(redis, lambda *_:True, enabled_orgs=[api.actor.org_id],
                                   access_seconds=300, family_seconds=600)
    sessions = api.app.state.desktop_inference.sessions
    old_access = sessions.access.side_effect
    sessions.access.side_effect = lambda token,org: (
        api.sessions.access(token, org) if token.startswith('xa.') else old_access(token, org))
    sessions.websocket_user.side_effect = api.sessions.websocket_user
    with monkeypatch.context() as m:
        m.setattr(AsyncRedis, 'from_url', lambda *a, **kw: AsyncRedis(
            unix_socket_path=playback_redis_socket, decode_responses=True))
        await api.manager.start_redis_listener()
        try:
            assert api.manager._redis_available
            yield api
        finally:
            await api.manager.stop_redis_listener()
            redis.close()


def assert_update(data, rid, phase, sequence):
    assert set(data) == {'type','request_id','phase','actual','sequence','updated_at','result_ready'}
    assert data['type'] == 'desktop.image.updated' and data['request_id'] == rid
    assert data['phase'] == phase and data['sequence'] == sequence
    assert data['result_ready'] is (phase=='confirmed')


async def test_multiple_devices_and_single_use(live):
    api = live
    mine = q.accepted(await q.submit(api,'mine'))
    theirs = q.accepted(await q.submit(api,'peer',token='other'))
    ticket = await issue(api, login(api, api.actor.user_id))
    assert await ws_ticket.consume_ws_ticket(ticket) is None
    second = await issue(api, login(api, api.actor.user_id))
    async with connection(api, ticket) as a, connection(api, second) as b:
        for device in [a,b]:
            assert (await device.receive())['type'] == 'websocket.accept'
            assert await device.subscribe(mine,theirs) == [mine]
            assert_update(await device.event(), mine, 'queued', 1)
        async with connection(api,ticket) as reused:
            assert (await reused.receive())['type'] == 'websocket.close'
        await api.queue.tick()
        for device in [a,b]:
            assert_update(await device.event(), mine, 'running', 2)
        first = next(iter(api.orders))
        api.orders[first] = 'success'
        await api.recovery.notification(first)
        await api.queue.tick()
        for device in [a,b]:
            event = await device.event()
            assert_update(event,mine,'confirmed',3)
            assert event['actual'] == 6
        assert not api.download.called
    async with connection(api,await issue(api,login(api,api.actor.user_id))) as c:
        assert (await c.receive())['type'] == 'websocket.accept'
        assert await c.subscribe(mine) == [mine]
        assert_update(await c.event(),mine,'confirmed',3)


async def test_lost_signal_compensation_and_logout(live, monkeypatch):
    api = live
    monkeypatch.setattr('api.routes.desktop_ws.SYNC_SECONDS', 0.05)
    session = login(api, api.actor.user_id)
    rid = q.accepted(await q.submit(api, 'lost'))
    async with connection(api, await issue(api, session)) as device:
        assert (await device.receive())['type'] == 'websocket.accept'
        assert await device.subscribe(rid) == [rid]
        assert_update(await device.event(), rid, 'queued', 1)
        api.ledger.redis = None
        assert (await api.http.post(q.cancel_path(rid))).status_code == 200
        assert_update(await device.event(), rid, 'refunded', 3)
        for phase in ['refunded', 'running', 'queued']:
            await api.manager._deliver_from_redis(dict(
                target_type='desktop_image', target_id=str(api.actor.user_id),
                org_id=str(api.actor.org_id), message={'request_id': rid, 'phase': phase}))
        await asyncio.sleep(0.12)
        await device.send(type='ping')
        assert await device.event() == {'type': 'pong'}
        api.sessions.logout(session['access_token'], session['refresh_token'], api.actor.org_id)
        assert (await device.receive())['code'] == 4001
    assert not api.manager.desktop_signals


@pytest.mark.parametrize('message', [
    {'type': 'desktop.image.subscribe', 'request_ids': ['invalid']},
    {'type': 'desktop.image.subscribe', 'request_ids': [str(q.uuid4()) for _ in range(51)]},
    {'type': 'subscribe', 'task_id': str(q.uuid4())},
])
async def test_forbidden_commands(live, message):
    async with connection(live, await issue(live, login(live, live.actor.user_id))) as device:
        assert (await device.receive())['type'] == 'websocket.accept'
        await device.send(**message)
        assert (await device.receive())['code'] == 1008
