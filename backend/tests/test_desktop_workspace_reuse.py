"""Local-only coverage for bounded media and employee-private reference reuse."""
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from PIL import Image

from services.desktop_inference import InferenceError
from services.desktop_workspace_media import inspect_file, thumbnail
from services.desktop_workspace_snapshots import PrivateSnapshots
from tests.test_desktop_integrated import (
    api, playback_redis_socket, pool, q, queue_api, subject, submit, tables,
)


async def test_twenty_jobs_share_two_originals_but_not_their_grants(api, pool):
    requests = [q.accepted(await submit(api, api.refs[:2], **{'Idempotency-Key': f'two-{i}'}))
                for i in range(20)]
    assert len(set(requests)) == 20 and not api.staged
    await api.queue.tick()
    assert len(api.orders) == 15 and await q.active(api) == 15
    for _ in range(6):
        api.orders.update(dict.fromkeys(api.orders, 'success'))
        await api.queue.tick()
        if not await q.active(api) and len(api.orders) == 20:
            break
    assert not await q.active(api) and len(api.orders) == 20
    for call in api.upstream.create_task_once.await_args_list:
        urls = call.args[0].input['input_urls']
        assert [api.staged[urlsplit(u).path[1:]] for u in urls] == [q.PNG, q.JPEG]
    assert api.bucket.put_object_from_file.call_count == 2
    assert api.bucket.sign_url.call_count == 40
    assert q.db.balance(pool, api.actor) == 180


async def test_revoked_asset_cannot_get_a_fresh_grant(api, pool):
    for _ in range(2):
        await api.workspace.resolve(api.actor, api.refs[0], 'image')
    assert api.bucket.put_object_from_file.call_count == 1
    with pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (api.refs[0],))
    with pytest.raises(InferenceError):
        await api.workspace.resolve(api.actor, api.refs[0], 'image')
    assert api.bucket.sign_url.call_count == 2
    assert all(call.args[0] == 'GET' and call.args[2] <= 900
               for call in api.bucket.sign_url.call_args_list)


def test_private_snapshots_are_scoped_and_limited(monkeypatch, tmp_path):
    clock = [123456]
    monkeypatch.setattr('services.desktop_workspace_snapshots.time', lambda: clock[0])
    owner = SimpleNamespace(org_id=uuid4(), user_id=uuid4())
    bucket, objects = Mock(), {}

    def store(key, path, headers):
        assert headers['x-oss-forbid-overwrite'] == 'true'
        assert headers['x-oss-object-acl'] == 'private'
        objects[key] = SimpleNamespace(headers=headers, content_length=len(q.PNG))

    bucket.object_exists.side_effect = objects.__contains__
    bucket.head_object.side_effect = objects.__getitem__
    bucket.put_object_from_file.side_effect = store
    args = tmp_path / 'x.png', len(q.PNG), 'image/png', sha256(q.PNG).hexdigest()
    key = PrivateSnapshots(bucket).stage(owner, *args)
    assert PrivateSnapshots(bucket).stage(owner, *args) == key
    assert bucket.put_object_from_file.call_count == 1
    for other in (SimpleNamespace(org_id=uuid4(), user_id=owner.user_id),
                  SimpleNamespace(org_id=owner.org_id, user_id=uuid4())):
        assert PrivateSnapshots(bucket).stage(other, *args) != key
    objects[key].headers.clear()
    with pytest.raises(ValueError):
        PrivateSnapshots(bucket).stage(owner, *args)
    clock[0] += 21600
    assert PrivateSnapshots(bucket).stage(owner, *args) != key


def test_chat_pixels_and_jpeg_budget(tmp_path):
    path = tmp_path / 'original.png'
    Image.new('RGB', (2000, 2000)).save(path)
    assert inspect_file(path, 'image', chat=True)[0] == 'image/png'
    Image.new('RGB', (2000, 2001)).save(path)
    assert inspect_file(path, 'image', edit=True)[0] == 'image/png'
    with pytest.raises(InferenceError) as error:
        inspect_file(path, 'image', chat=True)
    assert error.value.code == 'invalid_media'
    Image.effect_noise((1024, 1024), 200).save(path)
    jpeg = thumbnail(path, 'image')
    assert jpeg.startswith(b'\xff\xd8') and len(jpeg) <= 24 * 1024
