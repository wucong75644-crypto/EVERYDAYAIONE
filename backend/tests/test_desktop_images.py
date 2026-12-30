"""Desktop image boundaries with synthetic media, private bucket double and no network."""

import base64
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api.routes.desktop_images import image_router
from services.adapters.kie.client import KieAPIError, KieClient
from services.adapters.kie.models import CreateTaskResponse, QueryTaskResponse
from services.desktop_catalog import DesktopCatalog
from services.desktop_images import DesktopImages, PrivateReferences, checked_image
from services.desktop_inference import bind_inference


def picture(fmt='PNG', color='red'):
    out = BytesIO()
    Image.new('RGB', (8, 8), color).save(out, fmt)
    return out.getvalue()


PNG = picture()
JPEG = picture('JPEG')
FIELDS = {'model': 'everydayai-image-flare', 'prompt': '绘制测试图'}
GENERATE = '/api/v1/images/generations'
EDIT = '/api/v1/images/edits'
FILES = [('image[]', ('first.png', PNG, 'image/png')), ('image[]', ('last.jpg', JPEG, 'image/jpeg'))]


def receipt(state='success', task='task-1', url='https://output.example.com/media'):
    return QueryTaskResponse(code=200, msg='ok', data={
        'taskId': task, 'state': state, 'resultJson': json.dumps({'resultUrls': [url]}),
    })


@pytest.fixture
def api(monkeypatch):
    client = Mock(spec=KieClient)
    client.create_task_once.return_value = CreateTaskResponse(code=200, msg='ok', data={'taskId': 'task-1'})
    client.query_task.return_value = receipt()
    bucket = Mock()
    bucket.sign_url.side_effect = lambda method, key, ttl: f'https://input.example.com/{key}?signed=1'
    storage = PrivateReferences(bucket, host='input.example.com', ttl_seconds=120)
    provider = DesktopImages(client=client, storage=storage, result_hosts={'output.example.com'},
                             wait_seconds=2, poll_seconds=0.01)
    download = Mock(side_effect=lambda req: httpx.Response(
        200, headers={'content-type': 'image/png'}, stream=httpx.ByteStream(PNG),
    ))
    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', lambda **kwargs: httpx.MockTransport(download))
    app = FastAPI()
    ledger = Mock()
    allow = Mock(return_value=True)
    bind_inference(app, sessions=Mock(access=Mock(return_value='employee')),
                   ledger=ledger, enforce_limit=Mock())
    app.include_router(image_router(catalog=DesktopCatalog(allow=allow), provider=provider))
    with TestClient(app, headers={'Authorization': 'Bearer sample', 'X-Org-Id': 'org',
                                  'Idempotency-Key': 'one-call'}) as http:
        yield SimpleNamespace(http=http, client=client, bucket=bucket, ledger=ledger, allow=allow,
                              provider=provider, download=download)


@pytest.mark.parametrize('variant', ['flare', 'sunburst'])
@pytest.mark.parametrize('edit', [True, False])
def test_mapping_and_price(api, variant, edit):
    params = FIELDS | {'model': f'everydayai-image-{variant}', 'size': '1024x1024'}
    if edit:
        response = api.http.post(EDIT, data=params | {'n': '1'}, files=FILES)
    else:
        response = api.http.post(GENERATE, json=params)
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()['data'][0]['b64_json'], validate=True) == PNG
    api.client.create_task_once.assert_awaited_once()
    api.client.create_task.assert_not_called()
    api.client._schedule_shadow_upload.assert_not_called()
    request = api.client.create_task_once.await_args.args[0]
    model = f"gpt-image-2-5-{variant}-{'image' if edit else 'text'}-to-image"
    assert request.model == model
    assert request.callBackUrl is None
    assert request.input['aspect_ratio'] == '1:1'
    assert request.input['resolution'] == '1K'
    if edit:
        assert [c.args[1] for c in api.bucket.put_object.call_args_list] == [PNG, JPEG]
        keys = [c.args[0] for c in api.bucket.put_object.call_args_list]
        assert request.input['input_urls'] == [f'https://input.example.com/{k}?signed=1' for k in keys]
        assert [c.args[0] for c in api.bucket.delete_object.call_args_list] == keys
        for call in api.bucket.put_object.call_args_list:
            assert call.kwargs['headers']['x-oss-object-acl'] == 'private'
    else:
        assert 'input_urls' not in request.input
        api.bucket.put_object.assert_not_called()
    assert api.ledger.reserve.call_args.args[5:7] == (model, 6)
    assert [c[0] for c in api.ledger.mock_calls] == ['reserve', 'dispatch', 'accepted', 'finish']
    assert api.ledger.finish.call_args.args[1:] == (6, {'images': 1})


@pytest.mark.parametrize('changes', [
    {'size': '2048x2048'}, {'n': 2}, {'n': True}, {'response_format': 'url'},
    {'prompt': ' '}, {'prompt': 'x' * 20001}, {'image': 'file:///ref'}, {'background': 'opaque'},
])
def test_invalid_generation_never_reserves(api, changes):
    response = api.http.post(GENERATE, json=FIELDS | changes)
    assert response.status_code == 400
    api.ledger.reserve.assert_not_called()
    api.client.create_task_once.assert_not_called()


@pytest.mark.parametrize('files', [
    [('image[]', ('file.png', b'not a png', 'image/png'))],
    [('image[]', ('file.png', JPEG, 'image/png'))],
    [('image[]', (None, 'https://input.example.com/any'))],
    [('image', ('file.png', PNG, 'image/png'))],
    FILES * 9, FILES + [('mask', ('mask.png', PNG, 'image/png'))],
])
def test_edit_no_fallback(api, files):
    response = api.http.post(EDIT, data=FIELDS, files=files)
    assert response.status_code == 400
    if files[-1][0] == 'mask':
        assert response.json()['error']['code'] == 'unsupported_capability'
    api.ledger.reserve.assert_not_called()
    api.bucket.put_object.assert_not_called()
    api.client.create_task_once.assert_not_called()


def test_input_and_output_limits():
    assert checked_image(PNG, 'image/png', len(PNG)).content == PNG
    with pytest.raises(ValueError):
        checked_image(PNG, 'image/png', len(PNG) - 1)
    out = BytesIO()
    Image.new('L', (8193, 1)).save(out, 'PNG')
    with pytest.raises(ValueError):
        checked_image(out.getvalue(), 'image/png', 10000)


def test_reference_digest_ignores_random_boundary_but_not_order(api):
    for files in (FILES, FILES, FILES[::-1]):
        assert api.http.post(EDIT, data=FIELDS, files=files).status_code == 200
    a, b, c = [call.args[3] for call in api.ledger.reserve.call_args_list]
    assert a == b and a != c


def test_edit_permission_and_recheck(api):
    api.allow.side_effect = lambda org, user, model: model.endswith('text-to-image')
    assert api.http.post(EDIT, data=FIELDS, files=FILES).status_code == 403
    api.ledger.reserve.assert_not_called()
    api.allow.side_effect = [True, False]
    assert api.http.post(EDIT, data=FIELDS, files=FILES).status_code == 403
    api.ledger.failed.assert_called_once()
    api.client.create_task_once.assert_not_called()
    assert api.bucket.delete_object.call_count == 2


def test_temp_failure_before_submission_releases_only_once(api):
    api.bucket.sign_url.return_value = 'https://other.example.com/unsafe'
    api.bucket.sign_url.side_effect = None
    assert api.http.post(EDIT, data=FIELDS, files=FILES).status_code == 502
    api.client.create_task_once.assert_not_called()
    api.ledger.failed.assert_called_once()
    api.bucket.delete_object.assert_called_once()


@pytest.mark.parametrize('failure,status,refund', [
    (KieAPIError('private reason', status_code=400), 502, True),
    (KieAPIError('private reason', status_code=500), 502, False),
    (TimeoutError('private reason'), 504, False),
])
def test_no_retry_after_dispatch(api, failure, status, refund):
    api.client.create_task_once.side_effect = failure
    response = api.http.post(EDIT, data=FIELDS, files=FILES)
    assert response.status_code == status
    assert 'private reason' not in response.text
    api.client.create_task_once.assert_awaited_once()
    assert api.ledger.failed.call_count == int(refund)
    assert api.ledger.uncertain.call_count == int(not refund)
    assert api.bucket.delete_object.call_count == (2 if refund else 0)


def test_poll_failure_and_task_mismatch(api):
    api.client.query_task.side_effect = [receipt('waiting'), receipt('fail'), receipt(task='other')]
    assert api.http.post(GENERATE, json=FIELDS).status_code == 502
    api.ledger.failed.assert_called_once()
    assert api.http.post(GENERATE, json=FIELDS).status_code == 502
    api.ledger.uncertain.assert_called_once()
    api.ledger.finish.assert_not_called()


@pytest.mark.parametrize('url', [
    'https://output.example.com.evil.test/asset', 'https://a@output.example.com/asset',
    'http://output.example.com/asset', 'https://127.0.0.1/asset',
])
def test_receipt_does_not_authorize_arbitrary_fetch(api, url):
    api.client.query_task.return_value = receipt(url=url)
    assert api.http.post(GENERATE, json=FIELDS).status_code == 502
    api.download.assert_not_called()
    api.ledger.finish.assert_called_once()
    api.ledger.failed.assert_not_called()


@pytest.mark.parametrize('status,bytes_', [(302, PNG), (200, b'upstream error')])
def test_no_redirect_or_invalid_content(api, status, bytes_):
    api.download.side_effect = lambda req: httpx.Response(
        status, headers={'content-type': 'image/png', 'location': 'https://other.example.com/'},
        stream=httpx.ByteStream(bytes_),
    )
    assert api.http.post(GENERATE, json=FIELDS).status_code == 502
    api.download.assert_called_once()


async def test_recovery_reuses_task_without_repost(api):
    op = AsyncMock()
    api.client.query_task.side_effect = [receipt('generating'), receipt()]
    assert not await api.provider.reconcile(op, 'task-1', 'model', 6)
    assert await api.provider.reconcile(op, 'task-1', 'model', 6)
    op.finish.assert_awaited_once_with(6, {'images': 1})
    api.client.create_task_once.assert_not_called()


async def test_recovery_cleanup_only_original_request(api):
    op = AsyncMock(request_id='58d85214-798f-4f30-811f-1e774b40ce03')
    await api.provider.reconcile(op, 'task-1', 'gpt-image-2-5-flare-image-to-image', 6)
    api.bucket.batch_delete_objects.assert_called_once_with([
        f'desktop-input/58d85214798f4f30811f1e774b40ce03/{i}' for i in range(16)
    ])


ORIGINAL = '/api/v1/images/b331028f-5506-4429-8f4d-ad3e347e8fb6'


def original_order(api, *, edit=True, phase='confirmed'):
    from datetime import datetime, timezone
    api.ledger.image_result.return_value = {
        'created_at': datetime.fromtimestamp(1712345678, timezone.utc),
        'model_id': f"gpt-image-2-5-sunburst-{'image' if edit else 'text'}-to-image",
        'provider_id': 'task-1', 'alias': 'everydayai-image-sunburst',
        'phase': phase, 'route': EDIT if edit else GENERATE,
    }


@pytest.mark.parametrize('edit', [True, False])
def test_image_reattach_original_no_charge(api, edit):
    original_order(api, edit=edit)
    for _ in range(2):
        res = api.http.get(ORIGINAL)
        assert res.status_code == 200
        assert res.json() == {'created': 1712345678, 'data': [{'b64_json': base64.b64encode(PNG).decode()}]}
        assert res.headers['cache-control'] == 'no-store'
        assert res.headers['x-request-id'] != ORIGINAL.rsplit('/', 1)[-1]
        assert all(call.args[2] == api.ledger.image_result.return_value['model_id']
                   for call in api.allow.call_args_list)
    assert [call.args for call in api.client.query_task.await_args_list] == [('task-1',)] * 2
    assert [call[0] for call in api.ledger.mock_calls] == ['image_result', 'image_result']
    api.client.create_task_once.assert_not_called()
    api.bucket.put_object.assert_not_called()


@pytest.mark.parametrize('phase', ['reserved', 'submitting', 'accepted', 'unknown', 'refunded'])
def test_image_reattach_not_confirmed(api, phase):
    original_order(api, phase=phase)
    res = api.http.get(ORIGINAL)
    assert res.status_code == 409
    assert res.json()['error']['code'] == ('image_refunded' if phase == 'refunded' else 'image_not_ready')
    api.client.query_task.assert_not_called()
    assert [call[0] for call in api.ledger.mock_calls] == ['image_result']


@pytest.mark.parametrize('allowed', [[False], [True, False]])
def test_image_reattach_rechecks_permission(api, allowed):
    original_order(api)
    api.allow.side_effect = allowed
    res = api.http.get(ORIGINAL)
    assert res.status_code == 403 and 'b64_json' not in res.text
    assert api.client.query_task.await_count == len(allowed) - 1


def test_image_reattach_rechecks_session(api):
    from services.desktop_sessions import Denied
    original_order(api)
    api.http.app.state.desktop_inference.sessions.access.side_effect = ['employee', Denied()]
    res = api.http.get(ORIGINAL)
    assert res.status_code == 401 and 'b64_json' not in res.text


@pytest.mark.parametrize('kind', ['wrong_model', 'wrong_task', 'bad_url', 'empty', 'expired', 'timeout'])
def test_image_reattach_invalid_receipt_never_resubmits(api, kind):
    original_order(api)
    if kind == 'wrong_model':
        api.client.query_task.return_value.data['model'] = 'other'
    elif kind == 'wrong_task':
        api.client.query_task.return_value = receipt(task='another')
    elif kind == 'bad_url':
        api.client.query_task.return_value = receipt(url='https://untrusted.example.org/media')
    elif kind == 'empty':
        api.client.query_task.return_value.data['resultJson'] = json.dumps({'resultUrls': []})
    elif kind == 'expired':
        api.download.side_effect = lambda req: httpx.Response(403, stream=httpx.ByteStream(b''))
    elif kind == 'timeout':
        api.client.query_task.side_effect = TimeoutError()
    res = api.http.get(ORIGINAL)
    assert res.status_code == (504 if kind == 'timeout' else 502)
    assert res.headers['x-request-id'] == res.json()['request_id']
    assert all(token not in res.text for token in ('https://', 'task-1', 'b64_json'))
    assert [call[0] for call in api.ledger.mock_calls] == ['image_result']
    api.client.create_task_once.assert_not_called()


@pytest.mark.parametrize('length', [49151, 49152, 49153, 98306])
def test_image_response_no_intermediate_base64_padding(length):
    from api.routes.desktop_images import _image_response
    payload = b'\x83' * length
    response = _image_response(payload, 123)
    assert json.loads(response.body) == {
        'created': 123, 'data': [{'b64_json': base64.b64encode(payload).decode('ascii')}],
    }


def test_uploaded_reference_released_before_provider_wait(api, monkeypatch):
    import gc
    import weakref

    from api.routes import desktop_images as routes

    observed = []
    original = routes.checked_image

    def track(*args):
        value = original(*args)
        observed.append(weakref.ref(value))
        return value

    async def query(task):
        gc.collect()
        assert len(observed) == 1 and observed[0]() is None
        return receipt(task=task)

    monkeypatch.setattr(routes, 'checked_image', track)
    api.client.query_task.side_effect = query
    buf = BytesIO()
    Image.new('RGB', (1254, 1254), 'white').save(buf, 'PNG')
    png = buf.getvalue()
    api.download.side_effect = lambda req: httpx.Response(
        200, headers={'content-type': 'image/png'}, stream=httpx.ByteStream(png),
    )
    params = FIELDS | {'model': 'everydayai-image-sunburst', 'size': '1024x1024'}
    response = api.http.post(EDIT, data=params, files=[('image[]', ('reference.png', png, 'image/png'))])
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()['data'][0]['b64_json'], validate=True) == png
    assert api.client.create_task_once.await_args.args[0].input['aspect_ratio'] == '1:1'


def test_low_memory_rejects_before_charge(api, monkeypatch):
    monkeypatch.setattr('api.routes.desktop_images._low_memory', lambda: True)
    for response in (api.http.post(EDIT, data=FIELDS, files=FILES),
                     api.http.post(GENERATE, json=FIELDS)):
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'image_capacity'
        assert response.json()['request_id'] == response.headers['x-request-id']
    api.ledger.reserve.assert_not_called()
    api.client.create_task_once.assert_not_awaited()


ASYNC = {'Prefer': 'respond-async'}


def test_async_without_queue_never_falls_back_to_paid_sync(api):
    response = api.http.post(GENERATE, json=FIELDS, headers=ASYNC)
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'unsupported_capability'
    api.ledger.reserve.assert_not_called()
    api.client.create_task_once.assert_not_called()


def test_queued_guard_before_read_and_original_retrieval(api, monkeypatch):
    api.http.app.state.desktop_image_queue = object()
    monkeypatch.setattr('api.routes.desktop_images._low_memory', lambda: True)
    for response in (api.http.post(EDIT, data=FIELDS, files=FILES, headers=ASYNC),
                     api.http.post(GENERATE, json=FIELDS, headers=ASYNC),
                     api.http.get(ORIGINAL)):
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'image_capacity'
    api.bucket.put_object.assert_not_called()
    api.ledger.enqueue_image.assert_not_called()
    api.ledger.image_result.assert_not_called()


def test_queued_edit_only_hashes_persist_and_replay_uploads_removed(api):
    from hashlib import sha256
    from uuid import UUID

    api.http.app.state.desktop_image_queue = object()
    original = {}

    def enqueue(actor, *args):
        if not original:
            original.update(request_id=actor.request_id, phase='queued', actual=None)
        return original

    api.ledger.enqueue_image.side_effect = enqueue
    for _ in range(2):
        response = api.http.post(EDIT, data=FIELDS, files=FILES, headers=ASYNC)
        assert response.status_code == 202 and response.json() == original
        assert response.headers['preference-applied'] == 'respond-async'
        assert 'signed' not in response.text and 'b64_json' not in response.text
    payload = api.ledger.enqueue_image.call_args.args[-1]
    assert payload['references'] == [sha256(x).hexdigest() for x in (PNG, JPEG)]
    assert 'signed' not in json.dumps(payload)
    keys = [c.args[0] for c in api.bucket.put_object.call_args_list]
    assert keys[:2] == [f"desktop-input/{UUID(original['request_id']).hex}/{i}" for i in range(2)]
    assert [c.args[0] for c in api.bucket.delete_object.call_args_list] == keys[2:]
    assert len(set(keys)) == 4
    api.client.create_task_once.assert_not_called()


@pytest.mark.parametrize('known', [True, False])
def test_upload_cleanup_does_not_delete_ambiguous_commits(api, known):
    from services.desktop_inference import InferenceError

    api.http.app.state.desktop_image_queue = object()
    api.ledger.enqueue_image.side_effect = (
        InferenceError(402, 'insufficient_credits', '余额不足') if known else TimeoutError())
    response = api.http.post(EDIT, data=FIELDS, files=FILES, headers=ASYNC)
    assert response.status_code == (402 if known else 503)
    assert api.bucket.delete_object.call_count == (len(FILES) if known else 0)
    api.client.create_task_once.assert_not_called()


@pytest.mark.asyncio
async def test_queued_edit_signs_again_at_start_and_never_downloads(api):
    api.http.app.state.desktop_image_queue = object()
    api.ledger.enqueue_image.side_effect = lambda actor, *_: dict(
        request_id=actor.request_id, phase='queued', actual=None)
    result = api.http.post(EDIT, data=FIELDS, files=FILES, headers=ASYNC).json()
    api.bucket.sign_url.side_effect = lambda method, key, ttl: f'https://input.example.com/{key}?fresh=1'
    op = AsyncMock()
    op.request_id = result['request_id']
    args = api.ledger.enqueue_image.call_args.args
    await api.provider.submit_queued(op, args[5], args[-1], args[6])
    op.dispatch.assert_awaited_once()
    op.accepted.assert_awaited_once_with('task-1')
    api.client.create_task_once.assert_awaited_once()
    keys = [c.args[0] for c in api.bucket.put_object.call_args_list]
    assert api.client.create_task_once.await_args.args[0].input['input_urls'] == [
        f'https://input.example.com/{k}?fresh=1' for k in keys]
    api.client.query_task.assert_not_called()
    api.download.assert_not_called()


@pytest.mark.parametrize('edit', [False, True])
@pytest.mark.parametrize('mode', ['async', 'async_confirmed', 'sync', 'download_failed'])
def test_image_replay_keeps_original_receipt_id(api, edit, mode):
    api.http.app.state.desktop_image_queue = object()
    original = ORIGINAL.rsplit('/', 1)[-1]
    order = dict(request_id=original, phase='confirmed', actual=6)
    if mode == 'async':
        order.update(phase='queued', actual=None)
    api.ledger.enqueue_image.return_value = order
    original_order(api, edit=edit)
    if mode == 'download_failed':
        api.client.query_task.return_value = receipt(task='different')
    fields = FIELDS | {'model': 'everydayai-image-sunburst'}
    inputs = dict(data=fields, files=FILES) if edit else dict(json=fields)
    response = api.http.post(EDIT if edit else GENERATE, **inputs,
                             headers=ASYNC if mode.startswith('async') else {})
    assert response.headers['x-request-id'] == original
    assert api.ledger.enqueue_image.call_args.args[0].request_id != original
    if mode == 'download_failed':
        assert response.status_code == 502
        assert response.json()['request_id'] == original
    elif mode == 'sync':
        assert response.status_code == 200
        assert base64.b64decode(response.json()['data'][0]['b64_json']) == PNG
    else:
        assert response.status_code == (202 if mode == 'async' else 200)
        assert response.json() == order
    api.client.create_task_once.assert_not_called()
