"""Website changes, desktop authorized byte reads and private OSS upload metadata."""
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest
from api.routes import file_manage as web
from api.routes.desktop_workspace import BASE
from services.oss_service import OSSService
from tests.test_desktop_workspace_storage import api, database, png


async def store(client, folder='.'):
    return await client.post(BASE+'/upload', files={'file': ('样品.png',png(),'image/png')},
                             data={'sha256': sha256(png()).hexdigest(), 'target_dir': folder})


async def test_restore_same_name_creates_distinct_asset(api, database, tmp_path, monkeypatch):
    client, actor, other, ws = api
    monkeypatch.setattr('services.oss_service.get_oss_service',lambda:ws.oss)
    sync = AsyncMock(wraps=ws.oss.sync_workspace_file)
    monkeypatch.setattr(ws.oss, 'sync_workspace_file', sync)
    first = await store(client)
    assert first.status_code == 200, first.text
    aid = first.json()['asset']['asset_id']
    root = tmp_path/'org'/actor.org_id/actor.user_id
    (root/'sub').mkdir()
    await web.rename_workspace_item(actor,database,web.WorkspaceRenameRequest(
        old_path='样品.png',new_path='改名.png'))
    await web.move_workspace_item(actor,database,web.WorkspaceMoveRequest(src_path='改名.png',dest_dir='sub'))
    row, = ws.registry.query(actor, asset_id=aid)
    assert row['storage_key'] == 'sub/改名.png'
    await web.rename_workspace_item(actor,database,web.WorkspaceRenameRequest(old_path='sub',new_path='box'))
    assert len(sync.await_args_list) == 4
    assert all(call.kwargs['private'] for call in sync.await_args_list)
    assert sync.await_args.args[1].endswith('box/改名.png')
    uri = f'{BASE}/assets/{aid}/content'
    assert (await client.get(uri)).content == png()
    await web.delete_workspace_item(actor,database,web.WorkspacePathRequest(path='box/改名.png'))
    assert not ws.registry.query(actor,asset_id=aid)
    await web.rename_workspace_item(actor,database,web.WorkspaceRenameRequest(old_path='box',new_path='empty'))
    second = await store(client)
    assert second.json()['asset']['asset_id'] != aid
    assert (await client.get(uri+'?offset=0')).status_code == 404


async def test_oss_workspace_confidentiality(tmp_path):
    service = object.__new__(OSSService)
    service.bucket = Mock()
    service.get_url = Mock(return_value='https://example.invalid/')
    path = tmp_path/'sample.png'
    path.write_bytes(png())
    await service.sync_workspace_file(path, 'sample.png', private=True)
    await service.sync_workspace_thumbnail(path, 'sample.png', private=True)
    for method in (service.bucket.put_object_from_file, service.bucket.put_object):
        assert method.call_args.kwargs['headers']['x-oss-object-acl'] == 'private'
    await service.sync_workspace_file(path,'web.png')
    assert 'x-oss-object-acl' not in service.bucket.put_object_from_file.call_args.kwargs['headers']
