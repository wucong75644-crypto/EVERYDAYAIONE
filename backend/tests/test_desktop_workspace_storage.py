"""Local website workspace, actual registry RPC, isolated PG, fake blob store."""
import getpass
import hashlib
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from psycopg.conninfo import make_conninfo

from api.routes.desktop_workspace import BASE, workspace_router
from api.routes.file_browse import preview_workspace_file
from core.config import settings
from core.local_db import LocalDBClient
from services.assets.asset_registry import register_web_upload_best_effort
from services.desktop_images import PrivateReferences
from services.desktop_inference import InferenceError, Principal, bind_inference
from services.desktop_workspace import DesktopWorkspace
from services.desktop_workspace_registry import Registry


@pytest.fixture(scope='module')
def database(chat_image_postgres_socket):
    dsn = make_conninfo(host=chat_image_postgres_socket, dbname='postgres', user=getpass.getuser())
    db = LocalDBClient(dsn, min_size=1)
    root = Path(__file__).parent
    with db.pool.connection() as conn:
        schema = (root / 'fixtures/chat_image_lifecycle_schema.sql').read_text()
        conn.execute(schema[schema.index('CREATE TABLE users'):schema.index('CREATE TABLE credit_transactions')])
        for table in ('tasks', 'image_generations', 'conversation_attachment_refs'):
            conn.execute(f'CREATE TABLE {table}(id UUID PRIMARY KEY)')
        conn.execute((root.parent / 'migrations/145_user_assets.sql').read_text())
    yield db
    db.close()


def png(color='green'):
    buffer = io.BytesIO()
    Image.new('RGB', (40, 60), color).save(buffer, format='PNG')
    return buffer.getvalue()


class Store:
    async def sync_workspace_file(self, local, relative, *, private=False):
        assert local.is_file()
        return 'https://test.invalid/workspace/' + quote(relative)

    async def sync_workspace_thumbnail(self, local, relative, *, private=False):
        self.thumbnail = relative

    def put_object_from_file(self, key, filename, *, headers):
        assert headers['x-oss-object-acl'] == 'private'
        self.last = Path(filename).read_bytes()

    def sign_url(self, method, key, ttl):
        assert method == 'GET' and ttl <= 900
        return f'https://test.invalid/{key}?signature=fake'


@pytest.fixture
async def api(database, tmp_path, monkeypatch):
    actor = Principal(*(str(uuid4()) for _ in range(3)))
    other = Principal(*(str(uuid4()) for _ in range(3)))
    with database.pool.connection() as conn:
        for a in (actor, other):
            conn.execute('INSERT INTO users(id,credits) VALUES(%s,5)', (a.user_id,))
            conn.execute('INSERT INTO organizations(id) VALUES(%s)', (a.org_id,))
            for org in (actor.org_id, other.org_id):
                conn.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (org, a.user_id))
    monkeypatch.setattr(settings, 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(settings, 'file_workspace_enabled', True)
    monkeypatch.setattr(settings, 'oss_cdn_domain', 'test.invalid')
    store = Store()
    ws = DesktopWorkspace(tmp_path, Registry(database), store,
                          PrivateReferences(store, host='test.invalid', ttl_seconds=900))
    app = FastAPI()
    bind_inference(app, sessions=SimpleNamespace(access=lambda token, org: token),
                   ledger=None, enforce_limit=lambda *args: None)
    app.include_router(workspace_router(ws))
    headers = {'Authorization': 'Bearer ' + actor.user_id,
               'X-Org-Id': actor.org_id, 'Idempotency-Key': 'original'}
    async with httpx.AsyncClient(base_url='https://example.invalid', transport=httpx.ASGITransport(app=app),
                                 headers=headers) as client:
        yield client, actor, other, ws


async def upload(client, data=None, **kw):
    return await client.post(BASE + '/upload', files={'file': ('展示.png', data or png(), 'image/png')}, **kw)


async def test_registry_range_and_replay(api, database):
    client, actor, other, ws = api
    first = await upload(client)
    assert first.status_code == 200, first.text
    item = first.json()
    assert item == (await upload(client)).json()
    assert (await upload(client, png('blue'))).status_code == 409
    assert (await upload(client, b'not an image')).status_code == 400
    assert (await upload(client, png('blue'), headers={'Idempotency-Key': 'second'})).status_code == 200
    digest = hashlib.sha256(png()).hexdigest()
    query = await client.get(BASE + '/assets', params={'sha256': digest, 'q': '展示'})
    assert query.json()['data'] == [item]
    path = BASE + '/assets/' + item['asset_id']
    for header in ({'X-Org-Id': other.org_id}, {'Authorization': 'Bearer ' + other.user_id}):
        assert (await client.get(path + '/content', headers=header)).status_code == 404
        assert (await client.get(BASE + '/assets', headers=header)).json()['data'] == []
    for r, expected in (('bytes=1-4', png()[1:5]), ('bytes=-8', png()[-8:]), ('bytes=4-', png()[4:])):
        res = await client.get(path + '/content', headers={'Range': r})
        assert res.status_code == 206 and res.content == expected
    assert (await client.get(path + '/content', headers={'Range': 'bytes=99999-'})).status_code == 416
    assert (await client.get(path + '/thumbnail')).content.startswith(b'\xff\xd8')
    signed = await ws.resolve(actor, item['asset_id'], 'image')
    assert signed.startswith('https://test.invalid/desktop-input/') and ws.oss.last == png()
    with database.pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (item['asset_id'],))
    assert (await client.get(path + '/content')).status_code == 404
    with pytest.raises(InferenceError):
        await ws.resolve(actor, item['asset_id'], 'image')


async def test_archive_and_website_upload(api, tmp_path, database, monkeypatch):
    monkeypatch.setattr('api.routes.file_browse.get_db', lambda: database)
    client, actor, _, ws = api
    saved = await ws.archive(actor, actor.request_id, 'image', png())
    assert await ws.archived(actor, actor.request_id, 'image')
    assert saved['asset_id'] == (await ws.archive(actor, actor.request_id, 'image', png()))['asset_id']
    response = await preview_workspace_file(actor, path='下载/' + saved['name'], url=None, disposition='inline')
    with response.source:
        assert response.source.read() == png()
    root = tmp_path / 'org' / actor.org_id / actor.user_id
    original = root / '下载' / saved['name']
    assert ws.oss.thumbnail == original.relative_to(tmp_path).as_posix()
    path = root / 'web.png'
    path.write_bytes(png('red'))
    url = await ws.oss.sync_workspace_file(path, path.relative_to(tmp_path).as_posix())
    web = register_web_upload_best_effort(database, user_id=actor.user_id, org_id=actor.org_id,
                                          url=url, name=path.name, workspace_path=path.name,
                                          mime_type='image/png', size=path.stat().st_size)
    rid = web['asset']['id']
    assert (await client.get(f'{BASE}/assets/{rid}/content')).content == png('red')
    path.unlink()
    path.symlink_to(original)
    assert (await client.get(f'{BASE}/assets/{rid}/content')).status_code == 404
    with database.pool.connection() as conn:
        conn.execute("UPDATE org_members SET status='removed' WHERE user_id=%s", (actor.user_id,))
    assert (await client.get(BASE + '/assets')).status_code == 403


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='ffmpeg required for fixture')
async def test_video_thumbnail_and_archive(api, tmp_path):
    client, actor, _, ws = api
    path = tmp_path / 'clip.mp4'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:r=1:d=61',
                    '-an', '-c:v', 'mpeg4', str(path)], check=True)
    item = await ws.archive(actor, actor.request_id, 'video', path)
    rid = item['asset_id']
    assert (await client.get(f'{BASE}/assets/{rid}/thumbnail')).content.startswith(b'\xff\xd8')
    with pytest.raises(InferenceError):
        await ws.resolve(actor, rid, 'video')


async def test_storage_failures_do_not_publish_files(api, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    client, actor, _, ws = api
    root = tmp_path / 'org' / actor.org_id / actor.user_id
    with monkeypatch.context() as m:
        m.setattr(ws.oss, 'sync_workspace_file', AsyncMock(return_value=None))
        assert (await upload(client)).status_code == 503
    assert not list(root.rglob('*.png'))
    with monkeypatch.context() as m:
        m.setattr(ws.registry, 'register', Mock(side_effect=RuntimeError('offline')))
        assert (await upload(client)).status_code == 503
    assert not list(root.rglob('*.png'))
    assert (await upload(client)).status_code == 200
    assert len(list(root.rglob('*.png'))) == 1
    assert (await client.post(BASE + '/upload', files=[
        ('file', ('a.png', png(), 'image/png')), ('file', ('b.png', png(), 'image/png')),
    ])).status_code == 400


async def test_limits_and_unmounted_root(api, tmp_path, monkeypatch):
    client, _, _, ws = api
    response = await client.post(BASE + '/upload', headers={'Content-Length': str((50 << 20) + 1)},
                                 files={'file': ('small.png', png(), 'image/png')})
    assert response.status_code == 413
    ws.base = tmp_path / 'unmounted'
    assert not ws.available()
    assert (await upload(client)).status_code == 503
    assert not ws.base.exists()
    ws.base.mkdir()
    assert ws.available()
    assert (await upload(client)).status_code == 200
