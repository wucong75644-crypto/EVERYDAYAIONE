"""Website and desktop employees share real workspace and isolated SQL registrations."""
import asyncio
import base64
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.test_desktop_multimodal import clip  # noqa: F401
from services.desktop_inference import InferenceError, Principal
from services.desktop_workspace_upload import resolve, upload
from tests.test_desktop_workspace_storage import api, database, png  # noqa: F401


def digest(data):
    return hashlib.sha256(data).hexdigest()


async def put(ws, actor, data, folder=None, name='商品.png', sha=None, mime='image/png'):
    file = SimpleNamespace(filename=name, content_type=mime, file=io.BytesIO(data))
    return await upload(ws, actor, file, sha if sha is not None else digest(data), folder)


async def test_paste_duplicate_from_two_clients(api):
    _, actor, _, ws = api
    data = png()
    ws.oss.sync_workspace_file = AsyncMock(wraps=ws.oss.sync_workspace_file)
    items = await asyncio.gather(*(put(ws, actor, data, name=f'screenshot{i}.png') for i in range(6)))
    assert all(i == items[0] for i in items)
    assert items[0]['mime'] == 'image/png' and items[0]['source'] == 'upload'
    assert ws.oss.sync_workspace_file.await_count == 1
    assert len(ws.registry.query(actor, sha256=digest(data), limit=10)) == 1
    assert await resolve(ws, actor, digest(data), len(data)) == items[0]
    root = Path(ws._executor(actor).workspace_root)
    saved, = root.glob('上传/*/*.png')
    assert saved.read_bytes() == data
    # A manual upload still needs a visible entry with the requested filename.
    folder = saved.parent.relative_to(root).as_posix()
    manual = await put(ws, actor, data, folder, items[0]['name'])
    assert manual['asset_id'] != items[0]['asset_id']
    assert (saved.parent / manual['name']).read_bytes() == data


async def test_manual_scope_and_collision(api):
    _, actor, _, ws = api
    root = Path(ws._executor(actor).workspace_root)
    folders = ('产品/主图', '品牌/主图')
    for folder in folders:
        (root / folder).mkdir(parents=True)
    data, other = png(), png('red')
    a, b = folders
    original = await put(ws, actor, data, a)
    assert (root / a / '商品.png').read_bytes() == data
    assert await resolve(ws, actor, digest(data), len(data), a, '商品.png') == original
    assert await resolve(ws, actor, digest(data), len(data), b, '商品.png') is None
    assert await resolve(ws, actor, digest(data), len(data), a, '其他.png') is None
    again = await put(ws, actor, data, b)
    assert again['asset_id'] != original['asset_id']
    assert (root / b / '商品.png').read_bytes() == data
    duplicates = await asyncio.gather(*(put(ws, actor, other, a) for _ in range(3)))
    assert all(item == duplicates[0] for item in duplicates)
    assert (root / a / '商品.png').read_bytes() == data
    suffix, = (root / a).glob('商品_??????.png')
    assert suffix.read_bytes() == other
    assert duplicates[0]['name'] == suffix.name
    assert len(ws.registry.query(actor, sha256=digest(other), limit=10)) == 1
    assert await resolve(ws, actor, digest(other), len(other), a, '商品.png') is None
    assert await resolve(ws, actor, digest(other), len(other), a, suffix.name) == duplicates[0]


async def test_legacy_undeclared_media_access_and_removal(api, database):
    _, actor, other, ws = api
    root = Path(ws._executor(actor).workspace_root)
    path = root / '老文件' / '商品.png'
    path.parent.mkdir(parents=True)
    path.write_bytes(png())
    args = digest(png()), len(png())
    old = await resolve(ws, actor, *args)
    assert old['sha256'] == args[0] and old['name'] == path.name
    assert await put(ws, actor, png()) == old
    for org, user in [(other.org_id, actor.user_id), (actor.org_id, other.user_id)]:
        assert await resolve(ws, Principal(org, user, actor.request_id), *args) is None
    path.unlink()
    assert await resolve(ws, actor, *args) is None
    path.write_bytes(png())
    with database.pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (old['asset_id'],))
    assert await resolve(ws, actor, *args) is None
    fresh = await put(ws, actor, png(), '老文件')
    assert fresh['asset_id'] != old['asset_id']
    assert path.read_bytes() == png()
    with database.pool.connection() as conn:
        conn.execute("UPDATE org_members SET status='removed' WHERE user_id=%s", (actor.user_id,))
    with pytest.raises(InferenceError) as denied:
        await resolve(ws, actor, *args)
    assert denied.value.status == 403


async def test_invalid_media_paths_and_lookup_fault(api, tmp_path):
    _, actor, _, ws = api
    path = Path(ws._executor(actor).workspace_root)
    path.mkdir(parents=True)
    (path / 'alias').symlink_to(tmp_path)
    cases = [dict(sha='0'*64), dict(name='file.mp4'), dict(mime='video/mp4'),
             dict(name='../unsafe.png'), dict(folder='alias'), dict(folder='..'),
             dict(folder='/absolute'), dict(folder='staging'), dict(folder='missing')]
    for kw in cases:
        with pytest.raises(InferenceError):
            await put(ws, actor, png(), **kw)
    with pytest.raises(InferenceError):
        await put(ws, actor, b'not media')
    assert not ws.registry.query(actor)
    ws.registry.query = Mock(side_effect=RuntimeError('database unavailable'))
    with pytest.raises(RuntimeError):
        await resolve(ws, actor, digest(png()), len(png()))


async def test_new_upload_and_resolve_without_idempotency_header(api):
    client, _, _, _ = api
    del client.headers['Idempotency-Key']
    data = png()
    facts = {'sha256': digest(data), 'size': len(data)}
    path = '/api/desktop/workspace/'
    result = await client.post(path + 'resolve', json=facts)
    assert result.json() == {'asset': None}
    results = await asyncio.gather(*(client.post(
        path + 'upload', data={'sha256': facts['sha256'], 'target_dir': '.'},
        files={'file': ('手动.png', data, 'image/png')},
    ) for _ in range(3)))
    assert [r.status_code for r in results] == [200, 200, 200]
    assert all(r.json() == results[0].json() for r in results)
    item = results[0].json()['asset']
    assert item == dict(facts, name='手动.png', mime='image/png', source='upload', asset_id=item['asset_id'])
    for params in (facts, dict(facts, name='手动.png', target_dir='.')):
        response = await client.post(path + 'resolve', json=params)
        assert response.json() == {'asset': item}
        assert response.headers['X-Request-Id']


async def test_size_one_byte_over_is_rejected_before_decoding(api):
    _, actor, _, ws = api

    class Oversized:
        def seek(self, offset):
            self.remaining = 32_000_001

        def read(self, limit):
            taken = min(limit, self.remaining)
            self.remaining -= taken
            return b'0' * taken

    upload_file = SimpleNamespace(filename='test.png', content_type='image/png', file=Oversized())
    with pytest.raises(InferenceError) as rejected:
        await upload(ws, actor, upload_file, '0' * 64)
    assert rejected.value.status == 413 and rejected.value.code == 'file_too_large'
    assert not ws.registry.query(actor)


@pytest.mark.parametrize('system_mime', [None, 'application/octet-stream'])
async def test_webp_digest_survives_missing_system_mapping(api, monkeypatch, system_mime):
    from PIL import Image
    from services import desktop_workspace_browse as browse
    from uuid import uuid4

    client, actor, _, ws = api
    del client.headers['Idempotency-Key']
    monkeypatch.setattr(browse.mimetypes, 'guess_type', lambda *a, **kw: (system_mime, None))
    buf = io.BytesIO()
    Image.new('RGB', (48, 36), 'navy').save(buf, 'WEBP')
    data = buf.getvalue()
    facts = {'sha256': digest(data), 'size': len(data)}
    base = '/api/desktop/workspace/'
    result = await client.post(base + 'upload', data={'sha256': facts['sha256']},
                               files={'file': ('test.webp', data, 'image/webp')})
    assert result.status_code == 200
    item = result.json()['asset']
    assert item['mime'] == 'image/webp'
    assert (await client.post(base + 'resolve', json=facts)).json() == {'asset': item}
    fresh = Principal(actor.org_id, actor.user_id, str(uuid4()))
    assert await resolve(ws, fresh, **facts) == item
    repeated = await asyncio.gather(*(put(ws, fresh, data, name='test.webp', mime='image/webp')
                                      for _ in range(3)))
    assert all(x == item for x in repeated)
    assert len(ws.registry.query(actor, sha256=facts['sha256'], limit=10)) == 1
    root = Path(ws._executor(actor).workspace_root)
    (root / 'existing.WEBP').write_bytes(data)
    manual = dict(facts, target_dir='.', name='existing.WEBP')
    legacy = await resolve(ws, actor, **manual)
    assert legacy['mime'] == 'image/webp' and legacy['asset_id'] != item['asset_id']
    assert await resolve(ws, fresh, **manual) == legacy


async def test_existing_webp_file_registration_repaired_in_place(api, database):
    from PIL import Image
    _, actor, other, ws = api
    root = Path(ws._executor(actor).workspace_root)
    root.mkdir(exist_ok=True, parents=True)
    path = root / 'legacy.webp'
    Image.new('RGB', (32, 32), 'blue').save(path, 'WEBP')
    data = path.read_bytes()
    sha = digest(data)
    ws.registry.register(actor, 'desktop:existing:legacy', None, 'file', path.name,
                         ws._executor(actor).get_cdn_url(path.name), path.name,
                         ('application/octet-stream', len(data), sha))
    row, = ws.registry.query(actor, storage_key=path.name)
    assert await resolve(ws, other, sha, len(data)) is None
    item = await resolve(ws, actor, sha, len(data))
    assert item['asset_id'] == str(row['id']) and item['mime'] == 'image/webp'
    # A second reader may have selected the old file row before the first repair.
    assert ws.registry.backfill(actor, row, ('image/webp', len(data), sha), repair_webp=True)
    assert not ws.registry.backfill(actor, row, ('image/webp', len(data), '0' * 64), repair_webp=True)
    saved, = ws.registry.query(actor, sha256=sha, kind='image')
    assert saved['id'] == row['id'] and path.read_bytes() == data
    with database.pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (row['id'],))
    assert await resolve(ws, actor, sha, len(data)) is None


async def test_png_with_webp_name_does_not_satisfy_digest_lookup(api):
    _, actor, _, ws = api
    root = Path(ws._executor(actor).workspace_root)
    root.mkdir(exist_ok=True, parents=True)
    (root / 'wrong.webp').write_bytes(png())
    assert await resolve(ws, actor, digest(png()), len(png())) is None


async def test_supported_media_dedup_without_host_mapping(api, clip, monkeypatch):
    from PIL import Image
    from services import desktop_workspace_browse as browse

    _, actor, _, ws = api
    monkeypatch.setattr(browse.mimetypes, 'guess_type', lambda *a, **kw: (None, None))
    buf = io.BytesIO()
    Image.new('RGB', (40, 40), 'green').save(buf, 'JPEG')
    mp4 = base64.b64decode(clip['video_url']['url'].split(',')[1])
    for name, data, mime in [('a.png', png(), 'image/png'), ('b.JPEG', buf.getvalue(), 'image/jpeg'),
                             ('c.mp4', mp4, 'video/mp4')]:
        item = await put(ws, actor, data, name=name, folder='.', mime=mime)
        assert await resolve(ws, actor, digest(data), len(data)) == item
