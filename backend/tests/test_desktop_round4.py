"""Round four: a lost edit response must never require another paid generation."""
import asyncio
import base64
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from api.routes.desktop import DesktopServices, mount_desktop
from services.adapters.kie.client import KieClient
from services.adapters.kie.models import CreateTaskResponse, QueryTaskResponse
from services.desktop_catalog import DesktopCatalog
from services.desktop_images import DesktopImages
from services.desktop_inference import Principal
from tests import test_desktop_ledger

pool = test_desktop_ledger.pool
subject = test_desktop_ledger.subject
LOOKUP = '/api/desktop/requests/lookup'
IMAGES = '/api/v1/images/'
EDIT = IMAGES + 'edits'
GEN = IMAGES + 'generations'
ALIAS = 'everydayai-image-sunburst'
MODEL = 'gpt-image-2-5-sunburst-image-to-image'
KEY = 'client-edit-123'
HEADERS = {'Idempotency-Key': KEY, 'X-Original-Path': EDIT}
RESULT = 'https://result.invalid/file.png?signature=do-not-disclose'


@pytest.fixture
async def api(subject, pool, monkeypatch):
    ledger, actor = subject
    peer, other = str(uuid4()), str(uuid4())
    with pool.connection() as db:
        db.execute('INSERT INTO users(id,credits) VALUES(%s,100)', (peer,))
        db.execute('INSERT INTO organizations(id) VALUES(%s)', (other,))
        db.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s),(%s,%s)',
                   (actor.org_id, peer, other, actor.user_id))
    task = uuid4().hex
    upstream = Mock(spec=KieClient)
    upstream.create_task_once.return_value = CreateTaskResponse(code=200, msg='ok', data={'taskId': task})
    upstream.query_task.return_value = QueryTaskResponse(code=200, msg='ok', data={
        'taskId': task, 'model': MODEL, 'state': 'success',
        'resultJson': json.dumps({'resultUrls': [RESULT]}),
    })
    storage = AsyncMock()
    storage.put.return_value = 'https://input.invalid/private.png?signature=temporary'
    out = BytesIO()
    Image.new('RGB', (1254, 1254), 'blue').save(out, 'PNG')
    png = out.getvalue()
    download = Mock(side_effect=lambda req: httpx.Response(
        200, stream=httpx.ByteStream(png), headers={'content-type': 'image/png'}))
    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', lambda **kw: httpx.MockTransport(download))
    provider = DesktopImages(client=upstream, storage=storage, result_hosts={'result.invalid'})
    permit = Mock(return_value=True)
    deps = DesktopServices(sessions=Mock(), identity=Mock(), sms=Mock(), wecom=Mock(),
                           catalog=DesktopCatalog(allow=permit), ledger=ledger,
                           enforce_limit=Mock(), chat=Mock(), images=provider)
    deps.sessions.access.side_effect = lambda token, org: {'employee': actor.user_id, 'peer': peer}[token]
    app = FastAPI()
    mount_desktop(app, deps)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://local.invalid',
                                headers={'Authorization': 'Bearer employee', 'X-Org-Id': actor.org_id}) as http:
        yield SimpleNamespace(http=http, ledger=ledger, actor=actor, other=other, task=task, permit=permit,
                              recovery=app.state.desktop_recovery, storage=storage, upstream=upstream,
                              download=download, png=png, path=IMAGES + actor.request_id)


def pending(api):
    api.ledger.reserve(api.actor, EDIT, hashlib.sha256(KEY.encode()).hexdigest(), 'b'*64, ALIAS, MODEL, 6, None)
    api.ledger.dispatch(api.actor)
    api.ledger.accepted(api.actor, api.task)


def assert_one_debit(pool, actor):
    assert test_desktop_ledger.balance(pool, actor) == 94
    with pool.connection() as db:
        assert db.execute('SELECT change_amount,balance_after FROM credits_history WHERE user_id=%s',
                          (actor.user_id,)).fetchall() == [(-6, 94)]
        assert db.execute('SELECT amount,status FROM credit_transactions WHERE user_id=%s',
                          (actor.user_id,)).fetchall() == [(6, 'confirmed')]


def original_image(response, api):
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert base64.b64decode(response.json()['data'][0]['b64_json'], validate=True) == api.png
    assert 'signature=' not in response.text and api.task not in response.text


async def test_download_failure_lookup_concurrent_retrieval_and_replay(api, pool):
    # A full-size original crosses many response-encoding boundaries.
    large = BytesIO()
    Image.new('RGB', (1254, 1254), 'blue').save(large, 'PNG', compress_level=0)
    api.png = large.getvalue()
    form = {'model': ALIAS, 'prompt': '保留蓝色笔身', 'size': '1024x1024'}
    files = [('image[]', ('product.png', api.png, 'image/png'))]
    api.download.side_effect = [httpx.Response(502)] + [
        httpx.Response(200, stream=httpx.ByteStream(api.png), headers={'content-type': 'image/png'})
        for _ in range(2)]
    error = await api.http.post(EDIT, data=form, files=files, headers={'Idempotency-Key': KEY})
    assert error.status_code == 502
    assert error.headers['x-request-id'] == error.json()['request_id']
    assert error.json()['error']['code']
    submitted = api.upstream.create_task_once.await_args.args[0]
    assert submitted.model == MODEL
    assert submitted.input['aspect_ratio'] == '1:1' and submitted.input['resolution'] == '1K'
    assert submitted.input['input_urls'] == [api.storage.put.return_value]
    assert api.storage.put.await_args.args[1].content == api.png
    # Simulate a proxy dropping even the error headers. Only the original key and path survive.
    found = await api.http.get(LOOKUP, headers=HEADERS)
    assert found.status_code == 200 and found.headers['cache-control'] == 'no-store'
    order = found.json()['request_id']
    assert order == error.json()['request_id']
    assert found.json()['phase'] == 'confirmed' and found.json()['actual'] == 6
    assert found.json()['usage'] == {'images': 1}
    assert api.task not in found.text and KEY not in found.text
    assert_one_debit(pool, api.actor)
    for got in await asyncio.gather(*(api.http.get(IMAGES + order) for _ in range(2))):
        original_image(got, api)
    replay = await api.http.post(EDIT, data=form, files=files, headers={'Idempotency-Key': KEY})
    assert replay.status_code == 409 and replay.json()['request_id'] == order
    api.storage.put.assert_awaited_once()
    api.upstream.create_task_once.assert_awaited_once()
    api.upstream.create_task.assert_not_called()
    assert_one_debit(pool, api.actor)


async def test_crash_after_acceptance_settled_by_worker_only_once(api, pool):
    pending(api)
    first = await api.http.get(LOOKUP, headers=HEADERS)
    assert first.json()['phase'] == 'accepted' and first.json()['actual'] is None
    pending_image = await api.http.get(api.path)
    assert pending_image.status_code == 409 and pending_image.json()['error']['code'] == 'image_not_ready'
    api.upstream.query_task.assert_not_called()
    assert await api.recovery.notification(api.task)
    assert not await api.recovery.notification(api.task)
    original_image(await api.http.get(api.path), api)
    api.upstream.create_task_once.assert_not_called()
    api.storage.put.assert_not_called()
    assert_one_debit(pool, api.actor)


@pytest.mark.parametrize('scenario', ['peer', 'other_org', 'removed'])
async def test_wrong_owner_is_denied_without_upstream_access(api, pool, scenario):
    pending(api)
    api.ledger.finish(api.actor, 6, {'images': 1})
    if scenario == 'peer':
        api.http.headers['Authorization'] = 'Bearer peer'
    elif scenario == 'other_org':
        api.http.headers['X-Org-Id'] = api.other
    else:
        with pool.connection() as db:
            db.execute('DELETE FROM org_members WHERE user_id=%s AND org_id=%s',
                       (api.actor.user_id, api.actor.org_id))
    for response in (await api.http.get(LOOKUP, headers=HEADERS), await api.http.get(api.path)):
        assert response.status_code in (403, 404)
        assert api.actor.request_id not in response.text and api.task not in response.text
    api.upstream.query_task.assert_not_called()
    api.download.assert_not_called()
    assert_one_debit(pool, api.actor)


@pytest.mark.parametrize('scenario', ['revoked', 'revoked_during_download', 'wrong_task', 'wrong_model', 'bad_host'])
async def test_retrieval_checks_grant_and_trusted_receipt(api, pool, scenario):
    pending(api)
    api.ledger.finish(api.actor, 6, {'images': 1})
    receipt = api.upstream.query_task.return_value.data
    if scenario == 'revoked':
        api.permit.return_value = False
    elif scenario == 'revoked_during_download':
        def revoke(req):
            api.permit.return_value = False
            return httpx.Response(200, stream=httpx.ByteStream(api.png), headers={'content-type': 'image/png'})
        api.download.side_effect = revoke
    elif scenario == 'wrong_task':
        receipt['taskId'] = 'another-task'
    elif scenario == 'wrong_model':
        receipt['model'] = 'gpt-image-2-5-sunburst-text-to-image'
    else:
        receipt['resultJson'] = json.dumps({'resultUrls': ['https://other.invalid/file.png']})
    response = await api.http.get(api.path)
    if scenario.startswith('revoked'):
        assert response.status_code == 403
    else:
        assert response.status_code == 502 and response.json()['error']['code'] == 'image_result_unavailable'
    assert response.json()['request_id'] == response.headers['x-request-id']
    assert 'b64_json' not in response.text and api.task not in response.text and 'signature=' not in response.text
    if scenario == 'revoked':
        api.upstream.query_task.assert_not_called()
    if scenario != 'revoked_during_download':
        api.download.assert_not_called()
    api.upstream.create_task_once.assert_not_called()
    assert_one_debit(pool, api.actor)


async def test_lookup_binds_path_key_and_employee(api, pool):
    pending(api)
    api.ledger.failed(api.actor)
    assert (await api.http.get(LOOKUP, headers={**HEADERS, 'X-Original-Path': GEN})).status_code == 404
    assert (await api.http.get(LOOKUP, headers={**HEADERS, 'Idempotency-Key': 'missing'})).status_code == 404
    found = await api.http.get(LOOKUP, headers=HEADERS)
    assert found.json()['request_id'] == api.actor.request_id and found.json()['phase'] == 'refunded'
    assert found.json()['actual'] == 0
    refunded = await api.http.get(api.path)
    assert refunded.status_code == 409 and refunded.json()['error']['code'] == 'image_refunded'
    assert test_desktop_ledger.balance(pool, api.actor) == 100
    api.upstream.query_task.assert_not_called()
    second = Principal(api.actor.org_id, api.actor.user_id, str(uuid4()))
    api.ledger.reserve(second, GEN, hashlib.sha256(KEY.encode()).hexdigest(), 'd'*64, ALIAS,
                       'gpt-image-2-5-sunburst-text-to-image', 6, None)
    retrieved = await api.http.get(LOOKUP, headers={**HEADERS, 'X-Original-Path': GEN})
    assert retrieved.json()['request_id'] == second.request_id
    assert (await api.http.get(LOOKUP, headers=HEADERS)).json()['request_id'] == api.actor.request_id
    api.ledger.release_unsubmitted(second)


@pytest.mark.parametrize('headers', [
    {}, {'Idempotency-Key': KEY}, {'X-Original-Path': EDIT},
    {**HEADERS, 'X-Original-Path': 'https://other.invalid' + EDIT},
    {**HEADERS, 'Idempotency-Key': 'a'*129},
    [*HEADERS.items(), ('Idempotency-Key', 'second')],
    [*HEADERS.items(), ('X-Original-Path', GEN)],
])
async def test_lookup_rejects_malformed_identity(api, headers):
    response = await api.http.get(LOOKUP, headers=headers)
    assert response.status_code == 400 and response.json()['error']['code'] == 'invalid_request'
    api.upstream.query_task.assert_not_called()


async def test_retrieve_timeout_keeps_original_recoverable(api, pool):
    pending(api)
    api.ledger.finish(api.actor, 6, {'images': 1})
    api.upstream.query_task.side_effect = httpx.ReadTimeout('synthetic timeout')
    failed = await api.http.get(api.path)
    assert failed.status_code == 504
    assert failed.json()['request_id'] == failed.headers['x-request-id']
    assert failed.json()['error']['code'] == 'upstream_timeout'
    api.upstream.query_task.side_effect = None
    original_image(await api.http.get(api.path), api)
    api.upstream.create_task_once.assert_not_called()
    assert_one_debit(pool, api.actor)
