"""Billing gates, fencing, delayed callbacks, and crash boundaries against real PostgreSQL."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock

import pytest

from services import kie_mcp_task_flow as flow
from services.kie_mcp_recovery import credits, failure_details, recovery_view
from services.kie_video_pricing import PRICING_VERSION
from tests.test_kie_mcp_task_flow import db_store, kie_pg_root, payload


def policy():
    return {'status': 'complete', 'confidence': 'public_rate_estimate', 'pricing_version': PRICING_VERSION,
            'expires_at': (datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),
            'estimated_credits': '63', 'max_estimated_credits': '63'}


async def start(store, monkeypatch, quote=None):
    monkeypatch.setattr(flow, 'store', store)
    row, _ = await store.reserve('safe-retry', 'fingerprint', payload(), 'https://example.com', retry_policy=policy() if quote is None else quote)
    return await store.bind(row['id'], 'vendor-1')


def failed(task='vendor-1', charge=0, message='Internal Error, Please try again later.', code='500'):
    return {'taskId': task, 'state': 'fail', 'failCode': code, 'failMsg': message, 'creditsConsumed': charge}


async def due(store, row):
    await store.query('UPDATE public.kie_mcp_video_tasks SET next_check_at=now() WHERE id=%s RETURNING id', (row['id'],))
    return await store.claim()


@pytest.mark.parametrize('value', [None, True, False, '', 'NaN', 'Infinity', '-1', {}, []])
def test_unknown_or_invalid_billing_is_not_zero(value):
    assert credits(value) is None


@pytest.mark.parametrize('message,category', [
    ('Internal Error, Please try again later.', 'transient_provider_failure'),
    ('InternalError', 'transient_provider_failure'),
    ('Generation timed out', 'transient_provider_failure'),
    ('The service is busy. Please try again later.', 'transient_provider_failure'),
    ('Internal error: content rejected by safety policy', 'content_rejected'),
    ('Internal error: invalid parameter', 'invalid_input_or_media'),
    ('Failed to download image', 'image_fetch_failure'),
    ('Insufficient credits', 'account_or_balance'),
    ('Something unusual happened', 'unknown_provider_failure')])
def test_failure_classification(message, category):
    assert failure_details(failed(message=message))['category'] == category


def test_failure_reason_redacts_urls_and_tokens():
    failure = failure_details(failed(message='Could not fetch https://example.com/x?secret=yes token=abcdef bearer s3cret'))
    assert 'abcdef' not in failure['provider_message'] and 's3cret' not in failure['provider_message']
    assert 'secret=yes' not in failure['provider_message']


@pytest.mark.asyncio
@pytest.mark.parametrize('charge,message,reason', [
    (None, 'Internal Error', 'billing_unknown'), ('NaN', 'Internal Error', 'billing_unknown'),
    (False, 'Internal Error', 'billing_unknown'), (1, 'Internal Error', 'previous_attempt_charged'),
    (0, 'Safety policy rejection', 'non_retryable_failure'),
    (0, 'Failed to fetch image', 'non_retryable_failure'),
    (0, 'Unknown error', 'non_retryable_failure')])
async def test_failure_stops_without_any_post(db_store, monkeypatch, charge, message, reason):
    row = await start(db_store, monkeypatch)
    request = AsyncMock(return_value=failed(charge=charge, message=message))
    await flow.advance(await db_store.claim(), request)
    result = flow.task_view(await db_store.get(str(row['id'])))
    assert result['state'] == 'fail' and not result['continue_waiting']
    assert result['failure']['provider_message'] == message
    assert result['recovery']['stop_reason'] == reason
    assert await db_store.claim() is None
    assert [c.args[0] for c in request.await_args_list] == ['GET']


@pytest.mark.asyncio
@pytest.mark.parametrize('change,reason', [
    ({'status': 'partial'}, 'retry_price_unknown'),
    ({'confidence': 'declared_media_estimate'}, 'retry_price_unknown'),
    ({'expires_at': '2000-01-01T00:00:00+00:00'}, 'retry_price_stale'),
    ({'pricing_version': 'old'}, 'retry_price_stale'),
    ({'max_estimated_credits': '62'}, 'retry_budget_exceeded')])
async def test_unknown_price_or_budget_blocks_generation_retry(db_store, monkeypatch, change, reason):
    row = await start(db_store, monkeypatch, {**policy(), **change})
    request = AsyncMock(return_value=failed())
    await flow.advance(await db_store.claim(), request)
    saved = await db_store.get(str(row['id']))
    assert saved['state'] == 'fail' and saved['retry_stop_reason'] == reason
    assert request.await_count == 1


@pytest.mark.asyncio
async def test_bounded_retries_same_model_inputs_and_only_success_is_charged(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    posts = []
    async def request(method, path, **kwargs):
        if method == 'POST':
            posts.append(kwargs['json'])
            return {'taskId': 'vendor-'+str(len(posts)+1)}
        return failed(kwargs['params']['taskId'])
    # First and second zero-charge transient failures each reserve exactly one new attempt.
    for attempt in (1, 2):
        await flow.advance(await due(db_store, row), request)
        scheduled = await db_store.get(str(row['id']))
        view = flow.task_view(scheduled)
        assert scheduled['state'] == 'retry_wait' and view['continue_waiting']
        assert view['recovery']['attempt_number'] == attempt
        assert view['recovery']['total_credits'] == 0
        assert datetime.now(timezone.utc)+timedelta(seconds=25) < scheduled['next_check_at']
        assert await db_store.claim() is None
        # An old callback cannot override the retry delay.
        await db_store.wake(scheduled['active_callback_id'], scheduled['provider_task_id'])
        assert await db_store.claim() is None
        await flow.advance(await due(db_store, row), request)
    assert len(posts) == 2
    assert all(p['input'] == payload()['input'] and p['model'] == payload()['model'] for p in posts)
    assert len({p['callBackUrl'] for p in posts}) == 2
    # Success on third attempt. Prior IDs still resolve to the same logical task.
    result = {'taskId': 'vendor-3', 'state': 'success', 'creditsConsumed': 63,
              'resultJson': json.dumps({'resultUrls':['https://vendor.example/result.mp4']})}
    await flow.advance(await due(db_store, row), AsyncMock(return_value=result), AsyncMock(return_value=['https://oss.example/video.mp4']))
    saved = await db_store.get('vendor-1')
    assert saved['state'] == 'success' and saved['attempt_number'] == 3
    assert (await db_store.get('vendor-2'))['id'] == row['id']
    assert flow.task_view(saved)['recovery']['total_credits'] == 63
    assert len(saved['attempt_history']) == 2
    assert await db_store.claim() is None


@pytest.mark.asyncio
async def test_third_failure_exhausts_without_fourth_post(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    request = AsyncMock(return_value=failed())
    for attempt in (1, 2):
        await flow.advance(await due(db_store, row), request)
        request.return_value = {'taskId': 'vendor-'+str(attempt+1)}
        # The preflight GET must still return the old failure.
        request.side_effect = [failed('vendor-'+str(attempt)), {'taskId': 'vendor-'+str(attempt+1)}]
        await flow.advance(await due(db_store, row), request)
        request.side_effect = None
        request.return_value = failed('vendor-'+str(attempt+1))
    await flow.advance(await due(db_store, row), request)
    result = flow.task_view(await db_store.get(str(row['id'])))
    assert result['state'] == 'fail' and result['recovery']['stop_reason'] == 'retry_limit_reached'
    assert len([c for c in request.await_args_list if c.args[0] == 'POST']) == 2
    assert await db_store.claim() is None


@pytest.mark.asyncio
async def test_parallel_duplicate_workers_only_one_retry_post(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    claimed = await due(db_store, row)
    request = AsyncMock(side_effect=lambda method, path, **kw: failed() if method=='GET' else {'taskId':'vendor-2'})
    await asyncio.gather(*(flow.advance(dict(claimed), request) for _ in range(12)))
    assert len([c for c in request.await_args_list if c.args[0]=='POST']) == 1
    saved = await db_store.get(str(row['id']))
    assert saved['attempt_number'] == 2 and len(saved['attempt_history']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('new_charge', [None, 3])
async def test_recheck_billing_before_post(db_store, monkeypatch, new_charge):
    row = await start(db_store, monkeypatch)
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    request = AsyncMock(return_value=failed(charge=new_charge))
    await flow.advance(await due(db_store, row), request)
    saved = await db_store.get(str(row['id']))
    assert saved['state'] == 'fail' and saved['attempt_number'] == 1
    assert [c.args[0] for c in request.await_args_list] == ['GET']


@pytest.mark.asyncio
@pytest.mark.parametrize('post_result', [TimeoutError('POST response lost'), {}, {'taskId': 'bad/id'}])
async def test_retry_post_response_lost_recovers_by_unique_callback_without_repost(db_store, monkeypatch, post_result):
    row = await start(db_store, monkeypatch)
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    request = AsyncMock(side_effect=[failed(), post_result])
    await flow.advance(await due(db_store, row), request)
    unknown = await db_store.get('vendor-1')
    assert unknown['state'] == 'submission_unknown' and unknown['provider_task_id'] is None
    # Restart: no worker may recreate the uncertain attempt; old callback is ignored.
    assert await db_store.claim() is None
    await db_store.wake(row['id'], 'vendor-1')
    assert await db_store.claim() is None
    await db_store.wake(unknown['active_callback_id'], 'vendor-2')
    result = {**failed('vendor-2'), 'model': unknown['payload']['model'], 'param': json.dumps(unknown['payload'])}
    # Definitive unknown-charge failure must stop after recovery.
    result['creditsConsumed'] = None
    await flow.advance(await db_store.claim(), AsyncMock(return_value=result))
    saved = await db_store.get(str(row['id']))
    assert saved['provider_task_id'] == 'vendor-2' and saved['retry_stop_reason'] == 'billing_unknown'
    assert len([c for c in request.await_args_list if c.args[0]=='POST']) == 1


@pytest.mark.asyncio
async def test_expired_lease_cannot_dispatch_and_crash_after_reservation_never_replays(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    stale = await due(db_store, row)
    await db_store.query("UPDATE public.kie_mcp_video_tasks SET lease_until=now()-interval '1 second' WHERE id=%s RETURNING id", (row['id'],))
    assert await db_store.begin_retry(stale) is None
    current = await db_store.claim()
    unknown = await db_store.begin_retry(current)
    assert unknown['state'] == 'submission_unknown'
    # Simulated crash before or after sending: both are uncertain, so no second POST.
    assert await db_store.begin_retry(current) is None
    assert await db_store.claim() is None
    with pytest.raises(ValueError, match='identity conflict'):
        await db_store.bind(row['id'], 'stale-provider-id', row['active_callback_id'])


@pytest.mark.asyncio
async def test_mcp_reconnect_same_key_wait_and_list_never_create_another_attempt(db_store, monkeypatch, time_machine):
    from types import SimpleNamespace
    from services import kie_video_mcp as service
    time_machine.move_to('2026-12-11 12:00:00+08:00')
    monkeypatch.setattr(service, 'store', db_store)
    monkeypatch.setattr(flow, 'store', db_store)
    monkeypatch.setattr(service, 'get_settings', lambda: SimpleNamespace(kie_mcp_callback_base_url='https://example.com'))
    cache = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock(return_value=True))
    monkeypatch.setattr(service.RedisClient, 'get_client', AsyncMock(return_value=cache))
    provider = AsyncMock(return_value={'taskId': 'vendor-1'})
    monkeypatch.setattr(service, 'kie_request', provider)
    args = {'request_key': 'mcp-safe-retry-reconnect', 'prompt': 'A pencil rolls', 'max_estimated_credits': 63}
    def content(result):
        return json.loads(result[0].text)
    created = content(await service.mcp.call_tool('create_video', args))
    local = created['local_task_id']
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    original = (await db_store.get(local))['next_check_at']
    # Same-key replay through actual MCP, including concurrent clients, does not create a retry.
    replayed = await asyncio.gather(*(service.mcp.call_tool('create_video', args) for _ in range(12)))
    assert all(content(r)['reused'] and content(r)['state']=='retry_wait' for r in replayed)
    assert (await db_store.get(local))['next_check_at'] == original
    listing = content(await service.mcp.call_tool('list_video_tasks', {}))
    assert listing['tasks'][0]['recovery']['status'] == 'retry_scheduled'
    waiting = content(await service.mcp.call_tool('wait_video_task', {'task_id': 'vendor-1', 'wait_seconds': 1}))
    assert waiting['continue_waiting'] and not waiting['failed']
    assert waiting['failure']['provider_message'] and waiting['recovery']['next_retry_at']
    # Real retry submission, then success/OSS failure followed by archive-only recovery.
    retry_request = AsyncMock(side_effect=[failed(), {'taskId': 'vendor-2'}])
    await flow.advance(await due(db_store, await db_store.get(local)), retry_request)
    outcome = {'taskId': 'vendor-2', 'state': 'success', 'creditsConsumed': 63,
               'resultJson': json.dumps({'resultUrls':['https://vendor.example/result.mp4']})}
    await flow.advance(await due(db_store, await db_store.get(local)), AsyncMock(return_value=outcome),
                       AsyncMock(side_effect=RuntimeError('storage down')))
    await flow.advance(await due(db_store, await db_store.get(local)), provider,
                       AsyncMock(return_value=['https://oss.example/video.mp4']))
    complete = content(await service.mcp.call_tool('wait_video_task', {'task_id': 'vendor-1', 'wait_seconds': 1}))
    assert complete['state']=='success' and complete['storage_state']=='stored'
    assert complete['recovery']['total_credits']==63 and complete['recovery']['attempt_number']==2
    assert provider.await_count == 1  # Only the initial POST; archive recovery did not generate again.
    assert [c.args[0] for c in retry_request.await_args_list] == ['GET', 'POST']
    repeated = content(await service.mcp.call_tool('create_video', args))
    assert repeated['reused'] and repeated['state']=='success' and provider.await_count==1


@pytest.mark.asyncio
async def test_provider_late_success_before_retry_archives_without_post(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failed()))
    result = {'taskId': 'vendor-1', 'state': 'success', 'creditsConsumed': 63,
              'resultJson': json.dumps({'resultUrls':['https://vendor.example/result.mp4']})}
    request = AsyncMock(return_value=result)
    await flow.advance(await due(db_store, row), request, AsyncMock(return_value=['https://oss.example/video.mp4']))
    saved = await db_store.get(str(row['id']))
    assert saved['state']=='success' and saved['attempt_number']==1
    assert [c.args[0] for c in request.await_args_list] == ['GET']


def test_unknown_cumulative_cost_is_never_presented_as_zero_total():
    view = recovery_view({'state': 'fail', 'storage_state':'pending', 'credits_consumed':None,
                          'attempt_history':[{'credits_consumed':'0'}], 'retry_stop_reason':'billing_unknown'})
    assert view['total_credits'] is None and view['known_total_credits']==0
    assert view['billing_status']=='unknown' and view['status']=='stopped'
    assert 'Continue waiting' not in view['guidance']


@pytest.mark.asyncio
async def test_media_repair_concurrent_same_task_one_post(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    original = {**row['payload'], 'input': {**row['payload']['input'], 'image_urls': ['https://oss.example/image.jpg']}}
    await db_store.query('UPDATE public.kie_mcp_video_tasks SET payload=%s::jsonb WHERE id=%s RETURNING id', (json.dumps(original), row['id']))
    failure = failed(message='Image fetch failed. Use File Upload API.', code='400')
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failure))
    saved = await db_store.get(str(row['id']))
    assert saved['state'] == 'retry_wait' and not flow.task_view(saved)['failed']
    repaired = {**original, 'input': {**original['input'], 'image_urls': ['https://tempfile.example/repaired.jpg']}}
    from services import kie_mcp_media_repair as media
    monkeypatch.setattr(media, 'repair_payload', AsyncMock(return_value=repaired))
    request = AsyncMock(side_effect=lambda method, path, **kw: failure if method=='GET' else {'taskId': 'vendor-2'})
    claimed = await due(db_store, row)
    await asyncio.gather(*(flow.advance(dict(claimed), request) for _ in range(8)))
    posts = [c for c in request.await_args_list if c.args[0]=='POST']
    assert len(posts)==1 and posts[0].kwargs['json']['input']==repaired['input']
    saved = await db_store.get(str(row['id']))
    assert saved['id']==row['id'] and saved['fingerprint']==row['fingerprint']
    assert saved['attempt_history'][0]['media_repaired'] is True
    await flow.advance(await due(db_store, saved), AsyncMock(return_value=failed('vendor-2', message='Image fetch failed', code='400')))
    saved = await db_store.get(str(row['id']))
    assert saved['retry_stop_reason']=='media_repair_exhausted' and saved['attempt_number']==2


@pytest.mark.asyncio
@pytest.mark.parametrize('charge', [None, 5])
async def test_media_repair_never_runs_with_uncertain_or_positive_charge(db_store, monkeypatch, charge):
    row = await start(db_store, monkeypatch)
    from services import kie_mcp_media_repair as media
    repair = AsyncMock()
    monkeypatch.setattr(media, 'repair_payload', repair)
    request = AsyncMock(return_value=failed(charge=charge, message='Image fetch failed', code='400'))
    await flow.advance(await db_store.claim(), request)
    repair.assert_not_awaited()
    assert (await db_store.get(str(row['id'])))['state']=='fail'
    assert all(c.args[0]=='GET' for c in request.await_args_list)


@pytest.mark.asyncio
async def test_recovery_by_key_after_lost_receipt_never_posts(db_store, monkeypatch):
    from services import kie_video_mcp as service
    row = await start(db_store, monkeypatch)
    monkeypatch.setattr(service, 'store', db_store)
    provider = AsyncMock()
    monkeypatch.setattr(service, 'kie_request', provider)
    recovered = await service.recover_video_task(row['request_key'])
    assert recovered['local_task_id']==str(row['id'])
    missing = await service.recover_video_task('missing-original-key')
    assert missing['state']=='unknown' and not missing['failed']
    await db_store.query("UPDATE public.kie_mcp_video_tasks SET state='success',source_urls='[\"https://video.example/done.mp4\"]'::jsonb WHERE id=%s RETURNING id", (row['id'],))
    complete = await service.recover_video_task(row['request_key'])
    assert complete['next_action']=='deliver_and_finish' and not complete['continue_waiting']
    assert complete['video_urls'] and complete['storage_state']!='stored'
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_submission_stops_foreground_but_remains_recoverable(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    await db_store.query("UPDATE public.kie_mcp_video_tasks SET state='submission_unknown',provider_task_id=NULL,updated_at=now()-interval '3 minutes' WHERE id=%s RETURNING id", (row['id'],))
    from services import kie_video_mcp as service
    monkeypatch.setattr(service, 'store', db_store)
    result = await service.wait_video_task(str(row['id']), 1)
    assert result['next_action']=='report_unknown_and_finish'
    assert not result['continue_waiting'] and not result['failed']
    assert result['resume_call']['arguments']['request_key']==row['request_key']
    assert (await db_store.get(str(row['id'])))['state']=='submission_unknown'


@pytest.mark.asyncio
async def test_media_repair_preserves_actual_bytes_and_creative_inputs(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from PIL import Image
    from services import kie_mcp_media_repair as media
    from services import oss_service
    from core import config
    from services.adapters.kie.client import KieClient
    image = BytesIO()
    Image.new('RGB',(8,8),'red').save(image,format='PNG')
    content = image.getvalue()
    bucket = SimpleNamespace(get_object=lambda key: BytesIO(content))
    monkeypatch.setattr(oss_service,'get_oss_service',lambda: SimpleNamespace(bucket=bucket))
    monkeypatch.setattr(oss_service,'is_configured_external_oss_url',lambda url: True)
    monkeypatch.setattr(config,'get_settings',lambda: SimpleNamespace(kie_api_key='fake-test-key'))
    upload = AsyncMock(return_value='https://tempfile.example/fixed.png')
    monkeypatch.setattr(KieClient,'upload_image_bytes',upload)
    source = 'https://cdn.example/personal/7aaf08f8/images/uploaded/test.png'
    original = {'model':'wan/3-0-video','input':{'first_frame_url':source,'reference_image_urls':[source], 'prompt':'Magnetic door decoration','duration':16,'audio':False,'resolution':'720P'}}
    from uuid import uuid4
    result = await media.repair_payload({'id':uuid4(),'payload':original})
    assert upload.await_count==1 and upload.await_args.args[1]==content
    assert upload.await_args.args[2]=='image/png'
    assert original['input']['first_frame_url']==source
    for key in ('prompt','duration','audio','resolution'):
        assert result['input'][key]==original['input'][key]
    assert result['input']['first_frame_url']==result['input']['reference_image_urls'][0]


@pytest.mark.asyncio
async def test_media_repair_charge_changes_during_upload_blocks_post(db_store, monkeypatch):
    row = await start(db_store, monkeypatch)
    original = {**row['payload'], 'input': {**row['payload']['input'], 'image_urls':['https://oss.example/image.jpg']}}
    await db_store.query('UPDATE public.kie_mcp_video_tasks SET payload=%s::jsonb WHERE id=%s RETURNING id',(json.dumps(original),row['id']))
    failure = failed(message='Image fetch failed',code='400')
    await flow.advance(await db_store.claim(), AsyncMock(return_value=failure))
    from services import kie_mcp_media_repair as media
    monkeypatch.setattr(media,'repair_payload',AsyncMock(return_value=original))
    request = AsyncMock(side_effect=[failure,{**failure,'creditsConsumed':9}])
    await flow.advance(await due(db_store,row),request)
    assert [c.args[0] for c in request.await_args_list]==['GET','GET']
    saved = await db_store.get(str(row['id']))
    assert saved['retry_stop_reason']=='previous_attempt_charged' and saved['attempt_number']==1


@pytest.mark.asyncio
@pytest.mark.parametrize('status,denied', [(200,False),(403,True),(404,True),(500,False),(302,False)])
async def test_generic_failure_media_diagnosis_requires_owned_public_denial(monkeypatch,status,denied):
    import httpx
    from services import kie_mcp_media_repair as media, oss_service
    monkeypatch.setattr(oss_service,'is_configured_external_oss_url',lambda url: True)
    source='https://cdn.example/personal/7aaf08f8/images/uploaded/test.jpg'
    seen=[]
    def respond(request):
        seen.append(request)
        assert 'authorization' not in request.headers
        return httpx.Response(status)
    factory=httpx.AsyncClient
    monkeypatch.setattr(media.httpx,'AsyncClient',lambda **kw: factory(transport=httpx.MockTransport(respond),**kw))
    result=await media.diagnose_image_access({'payload':{'input':{'image_urls':[source]}}})
    assert bool(result)==denied and len(seen)==1
    if denied:
        assert result['anonymous_http_status']==status
    monkeypatch.setattr(oss_service,'is_configured_external_oss_url',lambda url: False)
    assert await media.diagnose_image_access({'payload':{'input':{'image_urls':[source]}}}) is None
    assert len(seen)==1


@pytest.mark.asyncio
async def test_generic_provider_error_with_verified_media_denial_repairs_before_retry(db_store,monkeypatch):
    row=await start(db_store,monkeypatch)
    original={**row['payload'],'input':{**row['payload']['input'],'image_urls':['https://oss.example/image.jpg']}}
    await db_store.query('UPDATE public.kie_mcp_video_tasks SET payload=%s::jsonb WHERE id=%s RETURNING id',(json.dumps(original),row['id']))
    failure=failed()
    await flow.advance(await db_store.claim(),AsyncMock(return_value=failure))
    from services import kie_mcp_media_repair as media
    diagnose=AsyncMock(return_value={'anonymous_http_status':403,'owned_image_count':1})
    monkeypatch.setattr(media,'diagnose_image_access',diagnose)
    repaired={**original,'input':{**original['input'],'image_urls':['https://tempfile.example/fixed.jpg']}}
    monkeypatch.setattr(media,'repair_payload',AsyncMock(return_value=repaired))
    request=AsyncMock(side_effect=[failure,failure,{'taskId':'vendor-2'}])
    await flow.advance(await due(db_store,row),request)
    saved=await db_store.get(str(row['id']))
    assert saved['attempt_number']==2 and saved['attempt_history'][0]['media_repaired']
    assert saved['attempt_history'][0]['failure']['transport_diagnosis']['anonymous_http_status']==403
    assert saved['payload']['input']==repaired['input']
    assert [c.args[0] for c in request.await_args_list]==['GET','GET','POST']
