"""Real routing, gateway, provider conversion and simulated workspace ACLs."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.desktop_inference import InferenceError
from tests import test_desktop_chat as chat
from tests import test_desktop_images as images
from tests import test_desktop_multimodal as mm

system = chat.system
api = images.api
A, B = str(uuid4()), str(uuid4())


def ref(asset_id=A, field='image_url'):
    return {'type': field, field: {'asset_id': asset_id}}


def attach(http):
    workspace = AsyncMock()
    http.app.state.desktop_workspace = workspace
    workspace.resolve.side_effect = lambda actor, aid, kind, **kw: (
        f'https://bucket.invalid/{aid}?token={uuid4().hex}')
    return workspace


@pytest.mark.parametrize('model', [mm.FAST, mm.MAX])
def test_chat_mixed_workspace_tool_continuation_and_sse(system, model):
    mm.enable(system, model)
    workspace = attach(system.client)
    body = mm.question(ref(), mm.image(), ref(B, 'video_url'), ref(), model=model, tools=chat.TOOLS)
    call = dict(index=0, id='c1', type='function', function=dict(name='local_status', arguments='{}'))
    system.events = [chat.part(tool_calls=[call]), chat.part('tool_calls'),
                     {'usage': chat.USAGE}, '[DONE]']
    result = system.client.post(chat.PATH, json=body)
    assert result.status_code == 200
    assert workspace.resolve.await_count == workspace.check.await_count == 2
    actor = workspace.resolve.await_args.args[0]
    assert (actor.user_id, actor.org_id) == ('employee', 'company')
    workspace.resolve.assert_any_await(actor, B, 'video')
    parts = system.posted[0]['messages'][0]['content']
    assert parts[0] == parts[3]
    assert parts[1] == body['messages'][0]['content'][1]
    assert parts[0]['image_url']['url'].startswith(f'https://bucket.invalid/{A}?token=')
    assert parts[2]['video_url']['url'].startswith(f'https://bucket.invalid/{B}?token=')
    assert 'asset_id' not in str(parts)
    assistant = result.json()['choices'][0]['message']
    body['messages'].extend([assistant, dict(role='tool', tool_call_id='c1', content='ok')])
    system.events = [chat.part('stop', content='ok'), {'usage': chat.USAGE}, '[DONE]']
    response = system.client.post(chat.PATH, json=dict(body, stream=True), headers={'Idempotency-Key': 'next'})
    assert '[DONE]' in response.text
    assert system.posted[1]['messages'][0]['content'][0] != parts[0]
    assert system.ledger.finish.call_count == 2
    assert 'token=' not in response.text + str(system.ledger.mock_calls)


def test_chat_idempotency_ignores_rotating_signature(system):
    mm.enable(system)
    attach(system.client)
    for rid in (A, A, B):
        assert system.client.post(chat.PATH, json=mm.question(ref(rid))).status_code == 200
    fingerprints = [c.args[3] for c in system.ledger.reserve.call_args_list]
    assert fingerprints[0] == fingerprints[1] != fingerprints[2]


def test_chat_permissions_and_limits_before_billing(system):
    mm.enable(system)
    mm.blocked(system, mm.question(ref()), 'unsupported_capability')
    workspace = attach(system.client)
    both = ref()
    both['image_url']['url'] = 'https://untrusted.invalid/x'
    mm.blocked(system, mm.question(both), 'invalid_request')
    mm.blocked(system, mm.question(ref('https://untrusted.invalid/x')), 'invalid_request')
    mm.enable(system, mm.replace(mm.FAST, max_workspace_images=8, max_inline_images=8))
    mm.blocked(system, mm.question(*([ref()] * 8), mm.image()), 'invalid_media')
    mm.blocked(system, mm.question(ref(), {'type': 'text', 'text': 'x' * (4 << 20)}), 'invalid_request')
    mm.enable(system, video=False)
    mm.blocked(system, mm.question(ref(B, 'video_url')), 'unsupported_capability')
    workspace.resolve.assert_not_called()
    workspace.resolve.side_effect = InferenceError(404, 'asset_not_found', '素材不可用')
    mm.blocked(system, mm.question(ref()), 'asset_not_found', 404)


def test_chat_removed_before_provider_refunds(system):
    mm.enable(system)
    workspace = attach(system.client)
    workspace.check.side_effect = InferenceError(404, 'asset_not_found', '素材不可用')
    response = system.client.post(chat.PATH, json=mm.question(ref()))
    assert response.status_code == 404
    assert not system.posted
    system.ledger.failed.assert_called_once()
    system.ledger.finish.assert_not_called()


def test_edit_order_signed_urls_never_persisted(api):
    workspace = attach(api.http)
    params = dict(images.FIELDS, model='everydayai-image-sunburst')
    for ids in ([A, B, A], [A, B, A], [B, A, A]):
        response = api.http.post(images.EDIT, json=dict(params, image_asset_ids=ids))
        assert response.status_code == 200
        urls = api.client.create_task_once.await_args.args[0].input['input_urls']
        assert [url.split('?')[0] for url in urls] == ['https://bucket.invalid/' + aid for aid in ids]
        assert 'token=' not in response.text
    actor = workspace.resolve.await_args.args[0]
    workspace.resolve.assert_any_await(actor, A, 'image', edit=True)
    assert workspace.resolve.await_count == workspace.check.await_count == 6
    fingerprints = [c.args[3] for c in api.ledger.reserve.call_args_list]
    assert fingerprints[0] == fingerprints[1] != fingerprints[2]
    assert 'token=' not in str(api.ledger.mock_calls)
    api.bucket.put_object.assert_not_called()
    api.bucket.delete_object.assert_not_called()


@pytest.mark.parametrize('ids', [[], ['https://untrusted.invalid/file'], [A] * 17, [''], A, [None]])
def test_edit_rejects_invalid_ids(api, ids):
    workspace = attach(api.http)
    response = api.http.post(images.EDIT, json=dict(images.FIELDS, image_asset_ids=ids))
    assert response.status_code == 400
    api.ledger.reserve.assert_not_called()
    workspace.resolve.assert_not_called()


def test_edit_no_fallback_when_inaccessible_or_revoked(api):
    body = dict(images.FIELDS, image_asset_ids=[A])
    assert api.http.post(images.EDIT, json=body).status_code == 400
    workspace = attach(api.http)
    assert api.http.post(images.GENERATE, json=body).status_code == 400
    assert api.http.post(images.EDIT, files=images.FILES, data=body).status_code == 400
    workspace.resolve.assert_not_called()
    workspace.resolve.side_effect = InferenceError(404, 'asset_not_found', '素材不可用')
    assert api.http.post(images.EDIT, json=body).status_code == 404
    api.ledger.reserve.assert_not_called()
    workspace.resolve.side_effect = None
    workspace.resolve.return_value = 'https://bucket.invalid/private?token=secret'
    workspace.check.side_effect = InferenceError(404, 'asset_not_found', '素材不可用')
    assert api.http.post(images.EDIT, json=body).status_code == 404
    api.ledger.failed.assert_called_once()
    api.client.create_task_once.assert_not_called()


def test_attachment_deadline_before_debit(system, monkeypatch):
    mm.enable(system)
    ws = attach(system.client)
    clock = iter((0, 1, 241))
    monkeypatch.setattr('services.desktop_workspace_inputs.monotonic', lambda: next(clock))
    mm.blocked(system, mm.question(ref()), 'media_capacity', 503)
    ws.resolve.assert_awaited_once()


def test_unmounted_workspace_preserves_inline_only(system):
    mm.enable(system)
    ws = attach(system.client)
    system.catalog._workspace_ready = lambda: False
    item, = system.client.get('/api/v1/models').json()['data']
    caps = item['capabilities']
    assert caps['max_workspace_images'] == caps['max_workspace_videos'] == 0
    assert caps['max_inline_images'] == 250
    mm.blocked(system, mm.question(ref()), 'invalid_media')
    ws.resolve.assert_not_called()


def test_image_token_estimate_before_debit(system):
    mm.enable(system, mm.replace(mm.FAST, context_window=131072))
    # Repeated image IDs or data URIs still consume context per occurrence.
    part = mm.image(dimensions=(1600, 1600))
    mm.blocked(system, mm.question(*([part] * 50)), 'invalid_media')
