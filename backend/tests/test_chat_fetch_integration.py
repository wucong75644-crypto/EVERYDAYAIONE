"""Chat image recovery with real child/credit/message rows, synthetic KIE HTTP and PNGs."""
import asyncio
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import psycopg
import pytest
from PIL import Image
from psycopg.types.json import Jsonb
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from core.config import Settings
from core.local_db import LocalDBClient
from core.redis import RedisClient
from services.adapters.base import ImageGenerateResult, TaskStatus
from services.adapters.kie.client import KieClient
from services.adapters.kie.image_adapter import KieImageAdapter
from services.adapters.kie.shadow_upload_store import (
    save_overseas_shadow_upload_status, save_overseas_shadow_upload_urls,
)
from services.file_executor import FileExecutor
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from services.handlers.chat_image_request import ChatImageInputResolver, freeze_image_request
from services.task_execution.user_control import scope_database
from services.task_limit_service import TaskLimitService
from tests.test_chat_latency_chain_postgres import private_redis as private_redis
from tests.test_skill_composition_postgres import seed, connect

pytest_plugins = ['tests.test_content_objects_postgres']
pytestmark = pytest.mark.asyncio

STAGED = 'https://isolated.invalid/staged.png'
OUTPUT = 'https://isolated.invalid/output.png'


def fetch_failure(order):
    return ImageGenerateResult(task_id=order, status=TaskStatus.FAILED, fail_code='400',
                               fail_msg='Image fetch failed. Check access settings or use our File Upload API instead.')


def success(order):
    return ImageGenerateResult(task_id=order, status=TaskStatus.SUCCESS, image_urls=[OUTPUT])


@pytest.fixture
async def attempt(content_db, private_redis, tmp_path, monkeypatch):
    assert psycopg.conninfo.conninfo_to_dict(content_db)['dbname'].startswith('chat_image_test_')
    f = seed(content_db)
    cfg = Settings(_env_file=None, database_url='postgresql://invalid/test', jwt_secret_key='test-only',
                   file_workspace_root=str(tmp_path), chat_image_async_enabled=True, kie_api_key='unused')
    monkeypatch.setattr('core.config.get_settings', lambda: cfg)
    monkeypatch.setenv('KIE_IMAGE_FETCH_FALLBACK_ENABLED', 'true')
    monkeypatch.delenv('KIE_SHADOW_OVERSEAS_PROXY', raising=False)
    redis = Redis.from_url(private_redis, decode_responses=True)
    for _ in range(100):
        try:
            await redis.ping()
            break
        except (RedisConnectionError, OSError):
            await asyncio.sleep(.02)
    monkeypatch.setattr(RedisClient, '_instance', redis)
    monkeypatch.setattr('api.deps.get_task_limit_service', AsyncMock(return_value=TaskLimitService(redis)))
    monkeypatch.setattr('services.websocket_manager.ws_manager.send_to_task_or_user', AsyncMock())
    db = LocalDBClient(psycopg.conninfo.make_conninfo(content_db, user='everydayai'), min_size=1, max_size=5)
    worker = ChatImageLifecycle(db, cfg)
    try:
        user = f['user']
        owner = SimpleNamespace(db=scope_database(db, user, None), user_id=user, workspace_user_id=user,
                                org_id=None, context_scope='user', conversation_id=f['conv'],
                                resource_manifest=None, execution_mode='interactive')
        files = FileExecutor(str(tmp_path), user, None)
        owner_hash = hashlib.md5(user.encode(), usedforsecurity=False).hexdigest()[:8]
        base = f'https://isolated.invalid/workspace/personal/{owner_hash}/'
        monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts', lambda: frozenset({'isolated.invalid'}))
        monkeypatch.setattr(FileExecutor, 'get_cdn_url', lambda self, path: base + path)
        image = files.resolve_safe_path('source.png')
        Image.new('RGB', (8, 8), 'red').save(image)
        with connect(f) as c:
            parts = [{'type': 'image', 'url': base + 'source.png', 'workspace_path': 'source.png'}]
            c.execute("UPDATE messages SET content=%s, status='completed' WHERE id=%s", (Jsonb(parts), f['message']))
        resolver = ChatImageInputResolver(owner, base_revision=0, input_message_id=f['message'])
        refs = resolver.resolve([{'message_id': f['message'], 'content_index': 0, 'role': 'input'}])
        origin = dict(parent_task_id=f['task'], actor_user_id=user, workspace_owner_id=user, org_id=None,
                      context_scope='user', conversation_id=f['conv'], turn_id=f['turn'],
                      input_message_id=f['message'], base_context_revision=0, tool_call_id='selected-4')
        args = dict(mode='image_to_image', prompt='Preserve this product. Change the setting.', aspect_ratio='1:1')
        snap = freeze_image_request(args, refs, origin=origin, max_requests=1, max_credits=12)
        with connect(f) as c:
            receipt = c.execute('SELECT accept_chat_image_request(%s,%s,%s,NULL)',
                                (f['task'], f['token'], Jsonb(snap))).fetchone()[0]
        assert receipt['outcome'] == 'accepted'
        case = SimpleNamespace(worker=worker, f=f, task_id=receipt['task_id'], mid=receipt['message_id'],
                               posts=[], first=uuid4().hex, second=uuid4().hex, image=image, snapshot=snap,
                               lost=False)

        async def save(urls, *args, **kwargs):
            assert urls == [OUTPUT]
            Image.new('RGB', (8, 8), 'blue').save(files.resolve_safe_path('result.png'))
            return [{'url': base + 'result.png', 'workspace_path': 'result.png'}]

        def provider_http(req):
            if req.method == 'GET':
                assert req.url.path == '/api/v1/jobs/recordInfo'
                assert req.url.params['taskId'] == case.first
                return httpx.Response(200, json=case.observation)
            assert req.method == 'POST' and req.url.path == '/api/v1/jobs/createTask'
            case.posts.append(json.loads(req.content))
            if len(case.posts) == 2 and case.lost:
                raise httpx.ReadTimeout('lost reply')
            order = case.first if len(case.posts) == 1 else case.second
            return httpx.Response(200, json={'code': 200, 'msg': 'success', 'data': {'taskId': order}})

        def adapter(model, **kwargs):
            client = KieClient('isolated')
            client._client = httpx.AsyncClient(base_url='https://isolated.invalid',
                                                transport=httpx.MockTransport(provider_http), trust_env=False)
            return KieImageAdapter(client, model)

        async def no_network(*args, **kwargs):
            raise AssertionError('unmocked network')

        monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', no_network)
        monkeypatch.setattr('services.file_upload.persist_media_urls_to_workspace', save)
        monkeypatch.setattr('services.adapters.factory.create_image_adapter', adapter)
        task = await worker.refresh({'id': case.task_id, 'user_id': user, 'org_id': None})
        await worker.submit(task)
        case.task = await worker.refresh(task)
        assert case.task['external_task_id'] == case.first
        assert len(case.posts) == 1
        original = deepcopy(case.posts[0])
        original.pop('callBackUrl', None)
        case.adapter = adapter
        case.request = original
        case.sources = [base + 'source.png']
        assert await save_overseas_shadow_upload_urls(case.first, case.sources, [STAGED], case.request)
        yield case
    finally:
        await worker.close()
        await redis.aclose()
        db.pool.close()


def assert_ledger(a, expected):
    amount = a.snapshot['estimated_credits']
    with psycopg.connect(a.f['dsn']) as c:
        rows = c.execute('SELECT amount,status FROM credit_transactions WHERE user_id=%s', (a.f['user'],)).fetchall()
        assert rows == [(amount, expected)]
        credits = c.execute('SELECT credits FROM users WHERE id=%s', (a.f['user'],)).fetchone()[0]
        assert credits == (100 if expected == 'refunded' else 100 - amount)
        assert c.execute("SELECT count(*) FROM tasks WHERE user_id=%s AND type='image'", (a.f['user'],)).fetchone()[0] == 1
        if expected in {'confirmed', 'refunded'}:
            status = c.execute('SELECT status FROM messages WHERE id=%s', (a.mid,)).fetchone()[0]
            assert status == ('completed' if expected == 'confirmed' else 'failed')


@pytest.mark.parametrize('final', ['confirmed', 'refunded'])
async def test_original_claim_survives_concurrency_and_stale_response(attempt, final):
    a = attempt
    worker = a.worker
    other = ChatImageLifecycle(worker.db, worker.settings)
    await asyncio.gather(worker.record_provider_result(a.task, fetch_failure(a.first)),
                         other.record_provider_result(deepcopy(a.task), fetch_failure(a.first)))
    current = await worker.refresh(a.task)
    assert current['external_task_id'] == a.second
    assert len(a.posts) == 2
    expected = deepcopy(a.posts[0])
    expected['input']['input_urls'] = [STAGED]
    assert a.posts[1] == expected
    await other.record_provider_result(a.task, success(a.first))
    await other.record_provider_result(a.task, fetch_failure(a.first))
    await other.advance(a.task)
    fresh = await worker.refresh(current)
    assert fresh['external_task_id'] == a.second
    assert fresh['request_params']['_media_lifecycle_v1']['phase'] == 'accepted'
    callback = success(a.second) if final == 'confirmed' else fetch_failure(a.second)
    await worker.record_provider_result(fresh, callback)
    await other.record_provider_result(fresh, callback)
    assert len(a.posts) == 2
    assert_ledger(a, final)
    await other.close()


async def test_pending_upload_resumes_on_new_worker_without_extending_wait(attempt):
    a = attempt
    assert await save_overseas_shadow_upload_status(a.first, 'pending', a.sources, a.request)
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    waiting = await a.worker.refresh(a.task)
    state = waiting['request_params']['_media_lifecycle_v1']['chat_fetch']
    assert state['phase'] == 'waiting'
    assert_ledger(a, 'pending')
    restarted = ChatImageLifecycle(a.worker.db, a.worker.settings)
    await restarted.advance(waiting)
    assert (await restarted.refresh(a.task))['request_params']['_media_lifecycle_v1']['chat_fetch'] == state
    assert len(a.posts) == 1
    assert await save_overseas_shadow_upload_urls(a.first, a.sources, [STAGED], a.request)
    await asyncio.gather(a.worker.advance(waiting), restarted.advance(waiting))
    current = await restarted.refresh(waiting)
    assert current['external_task_id'] == a.second
    await restarted.record_provider_result(current, success(a.second))
    assert len(a.posts) == 2
    assert_ledger(a, 'confirmed')
    await restarted.close()


async def test_lost_replacement_response_never_triggers_a_third_order(attempt):
    a = attempt
    a.lost = True
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    current = await a.worker.refresh(a.task)
    assert current['request_params']['_media_lifecycle_v1']['phase'] == 'uncertain'
    await a.worker.advance(current)
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    await a.worker.record_provider_result(a.task, success(a.first))
    assert_ledger(a, 'pending')
    with psycopg.connect(a.f['dsn']) as db:
        db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
           '{_media_lifecycle_v1,uncertain_deadline}',to_jsonb(now()-interval '1 second')) WHERE id=%s""",
                   (a.task_id,))
    await a.worker.advance(await a.worker.refresh(a.task))
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    assert len(a.posts) == 2
    assert_ledger(a, 'refunded')


@pytest.mark.parametrize('fault', [
    'off', 'original-success', 'different-code', 'invalid-parameter', 'policy', 'shadow-failed',
    'source-changed', 'different-prompt', 'wrong-url', 'legacy-cache', 'unsafe-staged',
])
async def test_no_recovery_outside_explicit_fetch_failure(attempt, fault, monkeypatch):
    a = attempt
    result = fetch_failure(a.first)
    if fault == 'off':
        monkeypatch.setenv('KIE_IMAGE_FETCH_FALLBACK_ENABLED', 'false')
    elif fault == 'original-success':
        result = success(a.first)
    elif fault == 'different-code':
        result.fail_code = '500'
    elif fault == 'invalid-parameter':
        result.fail_msg = 'Image fetch failed: invalid image format'
    elif fault == 'policy':
        result.fail_msg = 'Image fetch failed: policy rejected'
    elif fault == 'shadow-failed':
        assert await save_overseas_shadow_upload_status(a.first, 'failed', a.sources, a.request)
    elif fault == 'source-changed':
        Image.new('RGB', (8, 8), 'green').save(a.image)
    else:
        staged = STAGED
        if fault == 'different-prompt':
            a.request['input']['prompt'] = 'do not submit'
        elif fault == 'wrong-url':
            a.sources = ['https://isolated.invalid/other.png']
        elif fault == 'legacy-cache':
            a.request = None
        elif fault == 'unsafe-staged':
            staged = 'http://isolated.invalid/non-https.png'
        assert await save_overseas_shadow_upload_urls(a.first, a.sources, [staged], a.request)
    await a.worker.record_provider_result(a.task, result)
    await a.worker.advance(await a.worker.refresh(a.task))
    assert len(a.posts) == 1
    assert_ledger(a, 'confirmed' if fault == 'original-success' else 'refunded')


async def test_completion_routes_only_current_provider_receipt(attempt):
    from services.task_completion_service import TaskCompletionService
    a = attempt
    completion = TaskCompletionService(a.worker.scoped(a.task))
    assert await completion.process_result(a.first, fetch_failure(a.first))
    assert len(a.posts) == 2
    assert completion.get_task(a.first) is None
    assert completion.get_task(a.second)['id'] == a.task_id
    stale_timeout = ImageGenerateResult(task_id=a.first, status=TaskStatus.FAILED, fail_code='TIMEOUT')
    await a.worker.record_provider_result(a.task, stale_timeout)
    assert completion.get_task(a.second)['request_params']['_media_lifecycle_v1']['phase'] == 'accepted'
    assert await completion.process_result(a.second, success(a.second))
    assert await completion.process_result(a.second, success(a.second))
    assert len(a.posts) == 2
    assert_ledger(a, 'confirmed')


async def test_expired_upload_cannot_reopen_published_failure(attempt):
    a = attempt
    assert await save_overseas_shadow_upload_status(a.first, 'pending', a.sources, a.request)
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    with psycopg.connect(a.f['dsn']) as db:
        db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
            '{_media_lifecycle_v1,chat_fetch,deadline}',to_jsonb(extract(epoch FROM now())-1))
            WHERE id=%s""", (a.task_id,))
    waiting = await a.worker.refresh(a.task)
    await a.worker.advance(waiting)
    assert_ledger(a, 'refunded')
    assert await save_overseas_shadow_upload_urls(a.first, a.sources, [STAGED], a.request)
    await a.worker.advance(waiting)
    await a.worker.record_provider_result(a.task, fetch_failure(a.first))
    assert len(a.posts) == 1
    assert_ledger(a, 'refunded')


@pytest.mark.parametrize('mode', ['image-to-image', 'text-to-image'])
async def test_legacy_single_submit_never_uses_chat_recovery(mode, monkeypatch):
    """Direct generation keeps its existing POST and shadow callback."""
    from unittest.mock import Mock
    order = uuid4().hex
    posts = []
    model = 'gpt-image-2-5-sunburst-' + mode
    references = ['https://isolated.invalid/source.png'] if mode == 'image-to-image' else []

    def provider_http(request):
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={'code': 200, 'msg': 'success', 'data': {'taskId': order}})

    client = KieClient('isolated')
    client._client = httpx.AsyncClient(base_url='https://isolated.invalid',
                                       transport=httpx.MockTransport(provider_http), trust_env=False)
    old, chat = Mock(), Mock()
    monkeypatch.setattr(client, '_schedule_shadow_upload', old)
    monkeypatch.setattr('services.adapters.kie.chat_shadow.schedule', chat)
    adapter = KieImageAdapter(client, model)
    try:
        result = await adapter.generate(prompt='Retain original generation settings.', image_urls=references,
                                        wait_for_result=False, resolution='1K', _legacy_single_submit=True)
        assert result.task_id == order and len(posts) == 1
        assert posts[0]['model'] == model
        assert posts[0]['input'].get('input_urls', []) == references
        old.assert_called_once()
        assert old.call_args.kwargs['task_id'] == order
        chat.assert_not_called()
    finally:
        await adapter.close()


@pytest.mark.parametrize('abandoned', ['pending', 'missing', 'second-interruption'])
async def test_abandoned_staging_is_taken_over_only_once(attempt, monkeypatch, abandoned):
    """A fresh worker can recover a lost upload, never buy from its abandoned cache."""
    from services.adapters.kie import chat_shadow, shadow_upload_store
    a = attempt
    if abandoned == 'missing':
        redis = await RedisClient.get_client()
        assert await redis.delete(shadow_upload_store._cache_key(a.first))
    else:
        assert await save_overseas_shadow_upload_status(a.first, 'pending', a.sources, a.request)
    # Original issuer exited after persisting the provider order but before uploading.
    with psycopg.connect(a.f['dsn']) as db:
        db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
            '{_media_lifecycle_v1,accepted_at}',to_jsonb(now()-interval '20 seconds')) WHERE id=%s""",
                   (a.task_id,))
    original = await a.worker.refresh(a.task)
    await a.worker.record_provider_result(original, fetch_failure(a.first))
    waiting = await a.worker.refresh(original)
    initial = waiting['request_params']['_media_lifecycle_v1']['chat_fetch']
    assert initial['phase'] == 'waiting'
    assert len(a.posts) == 1
    assert_ledger(a, 'pending')
    transfers = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def resume(client, request, task_id, hashes, remaining, *, token):
        transfers.append(task_id)
        assert token and 12 <= remaining <= 101
        assert list(hashes) == [hashlib.sha256(a.image.read_bytes()).hexdigest()]
        assert request.model_dump(mode='json', exclude={'callBackUrl'}) == a.request
        entered.set()
        await release.wait()
        if abandoned != 'second-interruption':
            assert await save_overseas_shadow_upload_urls(task_id + ':resume', a.sources, [STAGED], a.request)

    monkeypatch.setenv('KIE_SHADOW_OVERSEAS_PROXY', 'http://isolated.invalid:7891')
    monkeypatch.setattr(chat_shadow, 'restage', resume)
    other = ChatImageLifecycle(a.worker.db, a.worker.settings)
    takeover = asyncio.create_task(other.advance(waiting))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(a.worker.advance(waiting), 3)
        claimed = await a.worker.refresh(waiting)
        claim = claimed['request_params']['_media_lifecycle_v1']['chat_fetch']
        assert claim['restaged'] and claim['deadline'] == initial['deadline']
        # A late completion in the old namespace must not supersede the claimant.
        assert await save_overseas_shadow_upload_urls(a.first, a.sources,
                                                       ['https://isolated.invalid/abandoned.png'], a.request)
        await a.worker.advance(claimed)
        assert len(a.posts) == 1
    finally:
        release.set()
        await asyncio.wait_for(takeover, 3)
        await other.close()

    for _ in range(2):
        await a.worker.advance(await a.worker.refresh(original))
    assert transfers == [a.first]
    if abandoned == 'second-interruption':
        assert len(a.posts) == 1
        with psycopg.connect(a.f['dsn']) as db:
            db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
                '{_media_lifecycle_v1,chat_fetch,deadline}',to_jsonb(extract(epoch FROM now())-1))
                WHERE id=%s""", (a.task_id,))
        await a.worker.advance(await a.worker.refresh(original))
        assert_ledger(a, 'refunded')
        assert len(a.posts) == 1
    else:
        assert len(a.posts) == 2
        assert a.posts[1]['input']['input_urls'] == [STAGED]
        await a.worker.record_provider_result(await a.worker.refresh(original), success(a.second))
        assert_ledger(a, 'confirmed')


async def test_chat_webhook_progress_with_failure_fields_never_dispatches(attempt, monkeypatch):
    from api.routes import webhook
    from unittest.mock import Mock
    a = attempt
    monkeypatch.setattr(webhook, 'get_settings', lambda: SimpleNamespace(callback_token='local'))
    dispatch = Mock()
    monkeypatch.setattr(webhook, '_start_processing', dispatch)
    data = dict(taskId=a.first, state='generating', failCode='400', failMsg=fetch_failure(a.first).fail_msg)
    request = SimpleNamespace(query_params={'token': 'local'}, json=AsyncMock(return_value={'code': 200, 'data': data}))
    response = await webhook.handle_webhook('kie', request, a.worker.scoped(a.task))
    assert response.status_code == 202 and json.loads(response.body) == {'status': 'pending'}
    dispatch.assert_not_called()
    current = await a.worker.refresh(a.task)
    lifecycle = current['request_params']['_media_lifecycle_v1']
    assert lifecycle['phase'] == 'accepted' and not lifecycle.get('chat_fetch')
    assert len(a.posts) == 1
    assert_ledger(a, 'pending')


async def parse_failure(a, channel, **fields):
    data = dict(taskId=a.first, state='fail', failCode='400', failMsg=fetch_failure(a.first).fail_msg, **fields)
    a.observation = dict(code=200, msg='success', data=data)
    if channel == 'callback':
        result = KieImageAdapter.parse_callback(a.observation)
    else:
        adapter = a.adapter(a.request['model'])
        try:
            result = await adapter.query_task(a.first)
        finally:
            await adapter.close()
    assert result.status == TaskStatus.FAILED and result.task_id == a.first and result.fail_code == '400'
    return result


@pytest.mark.parametrize('channel', ['callback', 'poll'])
async def test_clean_parsed_fetch_failure_can_recover(attempt, channel):
    a = attempt
    result = await parse_failure(a, channel, creditsConsumed=0, resultJson='{"resultUrls":[]}')
    await a.worker.record_provider_result(a.task, result)
    replacement = await a.worker.refresh(a.task)
    assert replacement['external_task_id'] == a.second and len(a.posts) == 2
    await a.worker.record_provider_result(replacement, success(a.second))
    assert_ledger(a, 'confirmed')


@pytest.mark.parametrize('channel', ['callback', 'poll'])
@pytest.mark.parametrize('evidence', ['charge', 'output'])
@pytest.mark.parametrize('waiting', [False, True])
async def test_conflicting_failure_never_buys_another_image(attempt, channel, evidence, waiting):
    a = attempt
    current = a.task
    if waiting:
        assert await save_overseas_shadow_upload_status(a.first, 'pending', a.sources, a.request)
        await a.worker.record_provider_result(current, await parse_failure(a, channel))
        current = await a.worker.refresh(current)
        assert current['request_params']['_media_lifecycle_v1']['chat_fetch']['phase'] == 'waiting'
    fields = {'creditsConsumed': 6} if evidence == 'charge' else {'resultJson': json.dumps({'resultUrls': [OUTPUT]})}
    await a.worker.record_provider_result(current, await parse_failure(a, channel, **fields))
    uncertain = await a.worker.refresh(current)
    assert uncertain['request_params']['_media_lifecycle_v1']['phase'] == 'uncertain'
    assert await save_overseas_shadow_upload_urls(a.first, a.sources, [STAGED], a.request)
    await a.worker.advance(uncertain)
    await a.worker.advance(current)
    await a.worker.record_provider_result(a.task, await parse_failure(a, channel))
    assert len(a.posts) == 1
    assert_ledger(a, 'pending')
    if evidence == 'output':
        await a.worker.record_provider_result(uncertain, success(a.first))
        assert_ledger(a, 'confirmed')
    else:
        with psycopg.connect(a.f['dsn']) as db:
            db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
                '{_media_lifecycle_v1,uncertain_deadline}',to_jsonb(now()-interval '1 second')) WHERE id=%s""",
                       (a.task_id,))
        await a.worker.advance(await a.worker.refresh(uncertain))
        assert_ledger(a, 'refunded')
    assert len(a.posts) == 1
