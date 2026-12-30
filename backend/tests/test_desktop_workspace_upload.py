"""Website and desktop employees share real workspace and isolated SQL registrations."""
import asyncio
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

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
