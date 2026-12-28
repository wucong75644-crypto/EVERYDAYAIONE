"""Exercise video HTTP -> quote -> SQL ledger -> real adapter with synthetic KIE responses."""
import asyncio
import base64
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import time_machine
from fastapi import FastAPI
from PIL import Image

from services.desktop_catalog import DesktopCatalog
from services.desktop_inference import bind_inference
from services.desktop_recovery import DesktopRecovery
from services.desktop_video import video_router
from services.desktop_video_provider import DesktopVideoProvider
from tests import test_desktop_ledger, test_sms_delivery

pool = test_desktop_ledger.pool
subject = test_desktop_ledger.subject
isolated_redis = test_sms_delivery.isolated_redis
ESTIMATE = '/api/v1/videos/estimate'
GENERATE = '/api/v1/videos/generations'
WAN = dict(model='everydayai-wan-3', prompt='展示文具包装', sound=True, duration_seconds=5)
KLING = dict(WAN, model='everydayai-kling-4')
RESULT = 'https://tempfile.aiquickdraw.com/product.mp4'


@pytest.fixture
async def api(subject, pool, isolated_redis):
    isolated_redis.flushdb()
    ledger, employee = subject
    colleague = str(uuid4())
    with pool.connection() as conn:
        conn.execute('UPDATE users SET credits=1000 WHERE id=%s', (employee.user_id,))
        conn.execute('INSERT INTO users(id, credits) VALUES(%s, 1000)', (colleague,))
        conn.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (employee.org_id, colleague))
    permit = Mock(return_value=True)
    catalog = DesktopCatalog(allow=permit, videos=True)
    sessions = Mock()
    sessions.access.side_effect = lambda token, org: {'employee': employee.user_id, 'peer': colleague}[token]
    app = FastAPI()
    bind_inference(app, sessions=sessions, ledger=ledger, enforce_limit=Mock(), permits=catalog.permits)
    provider_id = uuid4().hex
    state = SimpleNamespace(
        submissions=[], queries=[], permit=permit, failure=None, employee=employee, ledger=ledger,
        balance=lambda: test_desktop_ledger.balance(pool, employee), provider_id=provider_id,
        receipt=dict(taskId=provider_id, state='success', creditsConsumed='68.2',
                     resultJson=json.dumps({'resultUrls': [RESULT]})),
    )

    def upstream(request):
        if request.method == 'POST':
            payload = json.loads(request.content)
            state.submissions.append(payload)
            if state.failure == 'timeout':
                raise httpx.ReadTimeout('synthetic')
            if state.failure == 'rejected':
                return httpx.Response(200, json={'code': 422, 'data': None})
            state.receipt['model'] = payload['model']
            return httpx.Response(200, json={'code': 200, 'data': {'taskId': provider_id}})
        state.queries.append(request.url.params['taskId'])
        if state.failure == 'revoked':
            permit.return_value = False
        return httpx.Response(200, json={'code': 200, 'data': state.receipt})

    storage = AsyncMock()
    storage.put.return_value = 'https://private.invalid/input.png'
    state.storage = storage
    provider = DesktopVideoProvider('synthetic', storage, transport=httpx.MockTransport(upstream))
    state.recovery = DesktopRecovery(ledger, AsyncMock(), provider)
    app.include_router(video_router(catalog, provider, isolated_redis))
    headers = {'Authorization': 'Bearer employee', 'X-Org-Id': employee.org_id, 'Idempotency-Key': uuid4().hex}
    with time_machine.travel('2026-12-28 12:00:00+08:00'):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test',
                                     headers=headers) as state.client:
            yield state


async def quote(api, payload=WAN, maximum=80):
    response = await api.client.post(ESTIMATE, json=payload)
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['max_credits'] == maximum and data['quote_id']
    assert api.balance() == 1000 and not api.submissions
    api.storage.put.assert_not_awaited()
    return dict(payload, quote_id=data['quote_id'], max_credits=maximum)


async def submit(api, body):
    response = await api.client.post(GENERATE, json=body)
    assert response.status_code == 202, response.text
    assert api.provider_id not in response.text
    order = response.json()['request_id']
    assert response.headers['x-request-id'] == order
    return '/api/v1/videos/' + order


@pytest.mark.parametrize('payload,maximum', [
    (WAN, 80), (dict(WAN, resolution='480p'), 40), (dict(WAN, resolution='1080p'), 160),
    (KLING, 213), (dict(KLING, resolution='720p'), 143), (dict(KLING, dynamic_range='hdr'), 255),
    (dict(KLING, resolution='4k', dynamic_range='hdr'), 565),
])
async def test_supplier_price_tiers(api, payload, maximum):
    await quote(api, payload, maximum)


@pytest.mark.parametrize('payload', [
    dict(KLING, sound=False), {k: v for k, v in KLING.items() if k != 'sound'},
    dict(WAN, duration_seconds=-1), dict(WAN, model='wan/3-0-video'),
    dict(WAN, image_url='https://untrusted.invalid/input.png'), dict(WAN, creditsConsumed=1),
])
async def test_invalid_or_unapproved_options(api, payload):
    assert (await api.client.post(ESTIMATE, json=payload)).status_code == 400
    assert not api.submissions and api.balance() == 1000


async def test_quote_bound_to_actor_key_and_payload(api, isolated_redis):
    body = await quote(api)
    for changes, headers in [
        ({'max_credits': 81}, {}), ({'max_credits': 79}, {}), ({'prompt': '换产品'}, {}),
        ({'sound': False}, {}), ({}, {'Authorization': 'Bearer peer'}),
        ({}, {'Idempotency-Key': uuid4().hex}),
    ]:
        response = await api.client.post(GENERATE, json={**body, **changes}, headers=headers)
        assert response.status_code == 409, response.text
    keys = list(isolated_redis.scan_iter())
    assert keys and all(0 < isolated_redis.ttl(key) <= 300 for key in keys)
    isolated_redis.delete(*keys)
    assert (await api.client.post(GENERATE, json=body)).status_code == 409
    assert not api.submissions and api.balance() == 1000


async def test_revoked_and_insufficient_balance(api, pool):
    body = await quote(api)
    api.permit.return_value = False
    assert (await api.client.post(ESTIMATE, json=WAN)).status_code == 403
    assert (await api.client.post(GENERATE, json=body)).status_code == 403
    api.permit.return_value = True
    with pool.connection() as conn:
        conn.execute('UPDATE users SET credits=79 WHERE id=%s', (api.employee.user_id,))
    assert (await api.client.post(GENERATE, json=body)).status_code == 402
    assert not api.submissions and api.balance() == 79


async def test_concurrent_submit_and_query_one_charge(api, pool):
    body = await quote(api, KLING, 213)
    api.receipt['creditsConsumed'] = '212.5'
    responses = await asyncio.gather(*(api.client.post(GENERATE, json=body) for _ in range(4)))
    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409]
    order, = {r.json()['request_id'] for r in responses}
    assert api.balance() == 787 and len(api.submissions) == 1
    assert api.submissions[0]['input']['resolution'] == '1080p'
    path = '/api/v1/videos/' + order
    responses = await asyncio.gather(*(api.client.get(path) for _ in range(4)))
    for response in responses:
        assert response.status_code == 200, response.text
        assert api.provider_id not in response.text and RESULT in response.text
        assert response.json()['phase'] == 'confirmed' and response.json()['actual'] == 213
    assert set(api.queries) == {api.provider_id}
    replay = await api.client.post(GENERATE, json=body)
    assert replay.status_code == 409 and replay.json()['request_id'] == order
    assert len(api.submissions) == 1 and api.balance() == 787
    with pool.connection() as conn:
        rows = conn.execute('SELECT change_type,change_amount,balance_after FROM credits_history WHERE related_id=%s',
                            (order,)).fetchall()
        assert rows == [('video_generation_cost', -213, 787)]


async def test_private_result_and_cost_difference(api):
    path = await submit(api, await quote(api))
    assert api.balance() == 920
    assert api.submissions[0]['input']['resolution'] == '720P'
    other = await api.client.get(path, headers={'Authorization': 'Bearer peer'})
    assert other.status_code == 404 and RESULT not in other.text
    api.permit.return_value = False
    assert (await api.client.get(path)).status_code == 403
    assert not api.queries
    api.permit.return_value = True
    api.receipt['state'] = 'generating'
    pending = await api.client.get(path)
    assert pending.status_code == 200 and RESULT not in pending.text and api.balance() == 920
    api.receipt['state'] = 'success'
    final = await api.client.get(path)
    assert final.json()['actual'] == 69 and RESULT in final.text and api.balance() == 931
    other = await api.client.get(path, headers={'Authorization': 'Bearer peer'})
    assert other.status_code == 404 and RESULT not in other.text


@pytest.mark.parametrize('failure,status,balance', [('timeout', 503, 920), ('rejected', 502, 1000)])
async def test_ambiguous_and_definitive_failure(api, failure, status, balance):
    api.failure = failure
    body = await quote(api)
    first = await api.client.post(GENERATE, json=body)
    assert first.status_code == status
    replay = await api.client.post(GENERATE, json=body)
    assert replay.status_code == 409 and replay.json()['request_id'] == first.json()['request_id']
    assert len(api.submissions) == 1 and api.balance() == balance


@pytest.mark.parametrize('credits', [None, 'NaN', '-1', '0', '80.01'])
async def test_unverifiable_charge_keeps_original_hold(api, credits):
    path = await submit(api, await quote(api))
    api.receipt['creditsConsumed'] = credits
    result = await api.client.get(path)
    assert RESULT not in result.text and api.balance() == 920
    receipt = api.ledger.status(api.employee, path.split('/')[-1])
    assert receipt['actual'] is None and receipt['phase'] == 'unknown'
    assert result.status_code == 200 and result.json()['phase'] == 'unknown'
    api.receipt['creditsConsumed'] = '70'
    result = await api.client.get(path)
    assert result.json()['actual'] == 70 and RESULT in result.text
    assert len(api.submissions) == 1 and api.balance() == 930


def product(color):
    data = BytesIO()
    Image.new('RGB', (32, 32), color).save(data, 'PNG')
    return dict(kind='reference_image', mime='image/png', data_base64=base64.b64encode(data.getvalue()).decode())


async def test_quote_binds_media_and_selects_reference_endpoint(api):
    payload = dict(KLING, prompt='展示 @image_1', assets=[product('blue')])
    body = await quote(api, payload, 213)
    altered = dict(body, assets=[product('green')])
    assert (await api.client.post(GENERATE, json=altered)).status_code == 409
    api.storage.put.assert_not_awaited()
    assert api.balance() == 1000
    path = await submit(api, body)
    api.storage.put.assert_awaited_once()
    assert api.submissions[0]['model'] == 'kling-4.0/reference-to-video'
    assert 'https://private.invalid/input.png' in json.dumps(api.submissions)
    api.receipt.update(state='fail', creditsConsumed=0)
    failure = await api.client.get(path)
    assert failure.json()['phase'] == 'refunded' and RESULT not in failure.text
    assert api.balance() == 1000
    api.storage.cleanup.assert_awaited()


async def test_grant_revoked_while_uploading(api):
    body = await quote(api, dict(WAN, assets=[product('blue')]))

    async def revoke(*args):
        api.permit.return_value = False
        return 'https://private.invalid/input.png'

    api.storage.put.side_effect = revoke
    response = await api.client.post(GENERATE, json=body)
    assert response.status_code == 403
    assert not api.submissions and api.balance() == 1000
    api.storage.cleanup.assert_awaited()


async def test_price_expiry_blocks_new_work(api):
    body = await quote(api)
    with time_machine.travel('2027-03-01 12:00:00+08:00'):
        for path, payload in [(ESTIMATE, WAN), (GENERATE, body)]:
            response = await api.client.post(path, json=payload)
            assert response.status_code in (400, 403, 409, 503)
        assert api.balance() == 1000 and not api.submissions


async def test_price_expiry_does_not_forfeit_existing_order(api):
    path = await submit(api, await quote(api))
    with time_machine.travel('2027-03-01 12:00:00+08:00'):
        result = await api.client.get(path)
        assert result.status_code == 200 and result.json()['url'] == RESULT
        assert result.json()['actual'] == 69 and api.balance() == 931


async def test_recovery_and_client_reconnect(api, pool):
    path = await submit(api, await quote(api))
    order = path.split('/')[-1]
    with pool.connection() as conn, conn.transaction():
        conn.execute("SET LOCAL app.access_kind='worker'")
        conn.execute("UPDATE desktop_inference SET updated_at=now()-interval '1 hour' WHERE id=%s", (order,))
    await api.recovery.sweep(300)
    assert api.ledger.status(api.employee, order)['actual'] == 69
    assert api.queries == [api.provider_id] and len(api.submissions) == 1
    api.recovery.images.reconcile.assert_not_awaited()
    result = await api.client.get(path)
    assert result.json()['url'] == RESULT and api.balance() == 931
    assert len(api.submissions) == 1


async def test_membership_and_org_boundary(api, pool):
    path = await submit(api, await quote(api))
    another_org = str(uuid4())
    with pool.connection() as conn:
        conn.execute('INSERT INTO organizations(id) VALUES(%s)', (another_org,))
        conn.execute('INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)', (another_org, api.employee.user_id))
        conn.execute("UPDATE org_members SET status='inactive' WHERE org_id=%s", (api.employee.org_id,))
    other = await api.client.get(path, headers={'X-Org-Id': another_org})
    assert other.status_code == 404 and RESULT not in other.text
    inactive = await api.client.get(path)
    assert inactive.status_code == 403 and RESULT not in inactive.text
    assert not api.queries


async def test_grant_revoked_during_supplier_lookup(api):
    path = await submit(api, await quote(api))
    api.failure = 'revoked'
    response = await api.client.get(path)
    assert api.queries == [api.provider_id]
    assert response.status_code == 403 and RESULT not in response.text
