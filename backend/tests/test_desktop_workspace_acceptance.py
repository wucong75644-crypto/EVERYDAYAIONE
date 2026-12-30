"""Cross-route acceptance: real desktop SQL, registry RPC, website filesystem and Redis.
Only the session lookup, OSS and upstream transports use synthetic doubles.
"""
import base64
import hashlib
import json
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from api.routes.desktop import DesktopServices, mount_desktop
from api.routes.desktop_auth import RedisDesktopLimit
from api.routes.file_browse import list_workspace
from core.config import get_settings
from core.local_db import RpcCaller
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.desktop_catalog import DESKTOP_CHATS, DesktopCatalog
from services.desktop_images import PrivateReferences
from services.desktop_output_archive import archive_available
from services.desktop_production import QUOTAS
from services.desktop_video_provider import VideoReceipt
from services.desktop_workspace import DesktopWorkspace, Registry
from services.model_gateway import ModelGateway
from tests import test_desktop_chat as chat
from tests import test_desktop_ledger as db
from tests import test_desktop_multimodal as mm
from tests import test_desktop_round4 as image
from tests import test_sms_delivery

clip = mm.clip
pool = db.pool
subject = db.subject
api = image.api
isolated_redis = test_sms_delivery.isolated_redis
ASSETS = '/api/desktop/workspace/assets'
UPLOAD = '/api/desktop/workspace/upload'


@pytest.fixture(scope='module', autouse=True)
def tables(pool):
    with pool.connection() as conn, conn.transaction():
        conn.execute('CREATE TABLE tasks(id uuid PRIMARY KEY);'
                     'CREATE TABLE image_generations(id uuid PRIMARY KEY);'
                     'CREATE TABLE conversation_attachment_refs(id uuid PRIMARY KEY)')
        conn.execute((db.SQL / '145_user_assets.sql').read_text())
        conn.execute((db.SQL / '412_desktop_workspace_archive.sql').read_text())


@pytest.fixture
async def client(api, pool, tmp_path, monkeypatch, isolated_redis):
    actor = api.actor
    settings = get_settings().model_copy(update=dict(
        file_workspace_enabled=True, file_workspace_root=str(tmp_path), oss_cdn_domain='cdn.invalid'))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts', lambda: {'cdn.invalid'})
    monkeypatch.setattr('services.circuit_breaker.is_provider_available', lambda *_: True)
    monkeypatch.setattr('services.circuit_breaker.get_breaker', Mock())
    isolated_redis.flushdb()
    api.ledger.archive_outputs = True
    api.sent = []

    def transport(request):
        api.sent.append(json.loads(request.content))
        return httpx.Response(200, stream=chat.Data([
            chat.part('stop', content='ok'), {'usage': chat.USAGE}, '[DONE]']))

    def adapter(model, **kwargs):
        assert kwargs['org_id'] == actor.org_id
        obj = DashScopeChatAdapter('mock', model, session_cache_enabled=False)
        obj._client = httpx.AsyncClient(base_url='https://invalid.example/',
                                        transport=httpx.MockTransport(transport))
        return obj

    api.oss = AsyncMock()
    api.oss.sync_workspace_file.side_effect = lambda _, key, *, private: 'https://cdn.invalid/workspace/' + key
    api.bucket = Mock()
    api.bucket.sign_url.side_effect = lambda method, key, ttl: f'https://bucket.invalid/{key}?signature=mock'
    registry = Registry(SimpleNamespace(pool=pool, rpc=partial(RpcCaller, pool)))
    storage = PrivateReferences(api.bucket, host='bucket.invalid', ttl_seconds=900)
    workspace = DesktopWorkspace(tmp_path, registry, api.oss, storage)
    catalog = DesktopCatalog(allow=api.permit, videos=True,
                             chats=[replace(DESKTOP_CHATS[0], vision=True, video_input=True)],
                             workspace_ready=workspace.available,
                             workspace_outputs_ready=lambda: archive_available(pool))
    with pool.connection() as conn:
        api.peer = str(conn.execute('SELECT user_id FROM org_members WHERE org_id=%s AND user_id<>%s',
                                    (actor.org_id, actor.user_id)).fetchone()[0])
    sessions = Mock()
    sessions.access.side_effect = lambda token, org: api.actor.user_id if token == 'employee' else api.peer
    sessions.enabled_orgs = (actor.org_id,)
    identity = Mock()
    identity.bootstrap.return_value = {}
    app = FastAPI()
    mount_desktop(app, DesktopServices(
        sessions=sessions, identity=identity, sms=Mock(), wecom=Mock(), catalog=catalog,
        ledger=api.ledger, enforce_limit=RedisDesktopLimit(isolated_redis, QUOTAS),
        chat=ModelGateway(adapter_factory=adapter, event_publisher=Mock()),
        images=api.recovery.images, workspace=workspace))
    api.archive = app.state.desktop_recovery.archive
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://local.invalid',
                                headers=api.http.headers) as http:
        yield http


async def upload(client, data):
    result = await client.post(UPLOAD, files={'file': ('样品.png', data, 'image/png')},
                               headers={'Idempotency-Key': 'sample'})
    assert result.status_code == 200, result.text
    return result.json()


async def test_employee_workspace_roundtrip(client, api, pool):
    info = (await client.get('/api/desktop/bootstrap')).json()['capabilities']
    assert all(info[key] is True for key in ('workspace', 'workspace_chat', 'workspace_edit', 'workspace_outputs'))
    item = await upload(client, api.png)
    assert await upload(client, api.png) == item
    assert api.oss.sync_workspace_file.await_count == 1
    digest = hashlib.sha256(api.png).hexdigest()
    found = await client.get(ASSETS, params={'q': '样品', 'sha256': digest})
    assert found.json() == {'data': [item], 'has_more': False}
    aid = item['asset_id']
    path = f'{ASSETS}/{aid}'
    thumb = await client.get(path + '/thumbnail')
    assert thumb.status_code == 200 and thumb.content.startswith(b'\xff\xd8')
    tail = await client.get(path + '/content', headers={'Range': 'bytes=-31'})
    assert tail.status_code == 206 and tail.content == api.png[-31:]
    part = {'type': 'image_url', 'image_url': {'asset_id': aid}}
    response = await client.post(chat.PATH, headers={'Idempotency-Key': 'chat'},
                                 json=dict(model='xl-chat', messages=[dict(role='user', content=[part])]))
    assert response.status_code == 200, response.text
    assert 'signature=mock' in str(api.sent) and 'signature=' not in response.text
    before = db.balance(pool, api.actor)
    edit = await client.post(image.EDIT, headers={'Idempotency-Key': 'edit'},
                             json=dict(model=image.ALIAS, prompt='场景图', image_asset_ids=[aid]))
    image.original_image(edit, api)
    rid = edit.headers['x-request-id']
    assert api.bucket.sign_url.call_count == 2
    for method, key, ttl in (call.args for call in api.bucket.sign_url.call_args_list):
        assert method == 'GET' and key.startswith('desktop-input/') and 0 < ttl <= 900
    sync = api.oss.sync_workspace_file
    healthy = sync.side_effect
    sync.side_effect = OSError('temporary')
    assert await api.archive.step()
    image.original_image(await client.get(image.IMAGES + rid), api)
    sync.side_effect = healthy
    with api.ledger._cursor(api.actor) as cur:
        cur.execute('UPDATE desktop_inference SET archive_due_at=now() WHERE id=%s', (rid,))
    assert await api.archive.step()
    assert not await api.archive.step()
    listing = await list_workspace(api.actor, None, '下载')
    assert len(listing.items) == 1 and listing.items[0].size == len(api.png)
    rows = (await client.get(ASSETS)).json()['data']
    assert len(rows) == 2 and listing.items[0].name in {a['name'] for a in rows}
    assert db.balance(pool, api.actor) == before - 6
    api.upstream.create_task_once.assert_awaited_once()


async def test_no_workspace_cross_read_or_stale_reuse(client, api, pool):
    item = await upload(client, api.png)
    aid = item['asset_id']
    url = f'{ASSETS}/{aid}/content'
    edit = dict(model=image.ALIAS, prompt='场景图', image_asset_ids=[aid])
    for headers in ({'X-Org-Id': api.other}, {'Authorization': 'Bearer peer'}):
        listing = await client.get(ASSETS, params={'sha256': item['sha256']}, headers=headers)
        assert listing.json()['data'] == []
        assert (await client.get(url, headers=headers)).status_code == 404
        result = await client.post(image.EDIT, json=edit, headers={**headers, 'Idempotency-Key': 'test'})
        assert result.status_code == 404
    with pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (aid,))
    assert (await client.get(url)).status_code == 404
    blocked = await client.post(image.EDIT, json=edit, headers={'Idempotency-Key': 'test'})
    assert blocked.status_code == 404
    assert db.balance(pool, api.actor) == 100
    api.bucket.sign_url.assert_not_called()
    api.upstream.create_task_once.assert_not_called()


async def test_confirmed_video_visible_to_website_and_reusable_in_chat(client, api, pool, clip):
    data = base64.b64decode(clip['video_url']['url'].split(',', 1)[1])
    ledger, actor = api.ledger, api.actor
    ledger.reserve(actor, '/api/v1/videos/generations', 'a'*64, 'b'*64,
                   'everydayai-wan-3', 'wan/3-0-video', 80, None)
    ledger.dispatch(actor)
    ledger.accepted(actor, api.task)
    assert ledger.finish(actor, 80, {'videos': 1})
    provider = AsyncMock()
    provider.result_hosts = {'video.invalid'}
    provider.query.return_value = VideoReceipt('success', url='https://video.invalid/synthetic.mp4')
    api.archive.videos = provider
    api.download.side_effect = lambda _: httpx.Response(200, stream=httpx.ByteStream(data))
    assert await api.archive.step()
    assert not await api.archive.step()
    provider.query.assert_awaited_once()
    provider.generate.assert_not_called()
    assert db.balance(pool, actor) == 20
    item, = (await client.get(ASSETS, params={'kind': 'video'})).json()['data']
    listing = await list_workspace(actor, None, '下载')
    assert listing.items[0].name == item['name']
    assert item['sha256'] == hashlib.sha256(data).hexdigest()
    aid = item['asset_id']
    first = await client.get(f'{ASSETS}/{aid}/content', headers={'Range': 'bytes=0-127'})
    assert first.status_code == 206 and first.content == data[:128]
    ref = {'type': 'video_url', 'video_url': {'asset_id': aid}}
    result = await client.post(chat.PATH, headers={'Idempotency-Key': 'reuse'},
                               json=mm.question(ref))
    assert result.status_code == 200, result.text
    url = api.sent[0]['messages'][0]['content'][0]['video_url']['url']
    assert url.startswith('https://bucket.invalid/desktop-input/') and 'signature=mock' in url
    assert 'video.invalid' not in url
