"""The three website multipart paths index the same bytes the desktop can read."""
import hashlib
from io import BytesIO

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

from api.routes import file_upload, image
from api.routes.desktop_workspace import BASE
from tests.test_desktop_workspace_storage import api, database, png


@pytest.mark.parametrize('route', [file_upload.upload_file, file_upload.upload_to_workspace, image.upload_image])
async def test_web_upload_indexed_for_employee(api, database, monkeypatch, route):
    client, employee, _, ws = api
    monkeypatch.setattr('services.oss_service.get_oss_service', lambda: ws.oss)
    monkeypatch.setattr(route.__module__ + '.record_user_activity', lambda *a, **kw: None)
    content = png('orange')
    file = UploadFile(BytesIO(content), filename='demo.png', headers=Headers({'content-type': 'image/png'}))
    kwargs = {'target_dir': '产品'} if route is file_upload.upload_to_workspace else {}
    await route(employee, database, file=file, **kwargs)
    digest = hashlib.sha256(content).hexdigest()
    found = await client.get(BASE + '/assets', params={'sha256': digest})
    assert found.status_code == 200
    item, = found.json()['data']
    assert item['sha256'] == digest
    response = await client.get(BASE + '/assets/' + item['asset_id'] + '/content')
    assert response.status_code == 200 and response.content == content
