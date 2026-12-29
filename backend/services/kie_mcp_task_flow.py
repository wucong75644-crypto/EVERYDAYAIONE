"""Personal MCP orchestration: callbacks wake reconciliation; provider reads prove results."""
from core.database_guard import require_database_ready
import asyncio
import json
import re
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from loguru import logger
from services.kie_mcp_task_store import TaskStore
from services.kie_mcp_recovery import credits, failure_details, retry_delay, retry_stop_reason, recovery_view

from services.kie_mcp_archive import ArchiveFailure, failure_state, recovered_state

store = TaskStore()


def task_view(row):
    urls = row['archived_urls'] or row['source_urls']
    result = {'local_task_id': str(row['id']), 'task_id': row['provider_task_id'] or str(row['id']),
              'state': row['state'], 'video_urls': urls, 'failed': row['state'] == 'fail',
              'credits_consumed': float(row['credits_consumed']) if row.get('credits_consumed') is not None else None,
              'storage_state': row['storage_state'], 'model': row['payload']['model'],
              'created_at': row['created_at'].isoformat(), 'updated_at': row['updated_at'].isoformat(), 'request_key': row['request_key'],
              'prompt_preview': row['payload']['input'].get('prompt', '')[:120], 'error_code': row.get('error_code'),
              'continue_waiting': row['state'] not in ('success','fail'),
              'next_action': 'deliver_and_finish' if row['state']=='success' else 'report_failure_and_finish' if row['state']=='fail' else 'wait_same_task',
              'resume_call': {'tool': 'recover_video_task', 'arguments': {'request_key': row['request_key']}},
              'provider_task_id': row['provider_task_id'],
              'failure': (row.get('failure') or None) if row['state'] in ('fail','retry_wait') else None, 'recovery': recovery_view(row),
              'archive_recovery': row.get('archive_recovery') or {},
              'storage_next_retry_at': row['next_check_at'].isoformat() if row.get('next_check_at') and row['state']=='success' and row['storage_state']!='stored' else None}
    if row['state'] == 'submission_unknown' and (datetime.now(timezone.utc)-row['updated_at']).total_seconds() >= 120:
        result.update(continue_waiting=False, next_action='report_unknown_and_finish',
                      warning='Submission remains unconfirmed. Stop foreground waiting, preserve resume_call; server recovery continues. Never resubmit.')
    if row['state'] == 'success' and row['storage_state'] != 'stored':
        result['warning'] = 'Video generated; permanent storage pending. Current URLs may be temporary; storage retries do not regenerate video.'
    if row['state'] == 'retry_wait':
        result['warning'] = 'Recoverable generation failure with zero charge confirmed; server retry scheduled. Wait on the same task.'
    if row['state'] == 'submission_unknown':
        result.setdefault('warning', 'Submission outcome unknown; keep waiting by local_task_id. Never submit again with a new request_key.')
    return result


def verified_unknown(row, record):
    """Only bind a response-lost create when provider's saved callback and inputs match."""
    try:
        params = record.get('param')
        params = json.loads(params) if isinstance(params, str) else params
        inputs = params.get('input')
        inputs = json.loads(inputs) if isinstance(inputs, str) else inputs
        return (record.get('model') == row['payload']['model']
                and params.get('callBackUrl') == row['payload'].get('callBackUrl')
                and bool(params.get('callBackUrl'))
                and isinstance(inputs, dict)
                and all(inputs.get(k) == v for k, v in row['payload']['input'].items()))
    except (ValueError, AttributeError, TypeError):
        return False


async def archive(row, urls):
    from services.oss_service import get_oss_service
    from services.handlers.native_video_storage import persist
    stage = 'configuration'
    def report_stage(value):
        nonlocal stage
        stage = value
    try:
        oss = get_oss_service()
        owner = str(uuid5(NAMESPACE_URL, 'everydayai:personal-kie-mcp'))
        outputs = []
        for index, url in enumerate(urls):
            task = {'id': str(uuid5(row['id'], str(index))), 'user_id': owner, 'org_id': None}
            saved = await persist(oss, task, url, stage_hook=report_stage)
            outputs.append(saved['url'])
        return outputs
    except Exception as error:
        raise ArchiveFailure(stage, error) from error



async def submit_retry(row, request):
    """Reservation is durable before this single POST. Any uncertainty waits for verified callback."""
    try:
        data = await request('POST', 'createTask', json=row['payload'])
        provider_id = data.get('taskId')
        if isinstance(provider_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,200}', provider_id):
            await store.bind(row['id'], provider_id, row['active_callback_id'])
    except Exception as error:
        logger.warning('kie_mcp_retry_submission_unknown | task={} error_type={}', str(row['id']), type(error).__name__)


async def advance(row, request=None, archiver=None):
    if request is None:
        from services.kie_video_mcp import kie_request
        request = kie_request
    archiver = archiver or archive
    try:
        provider_id = row['provider_task_id'] or row['callback_candidate']
        if row['state'] == 'success':
            record = None
            urls = row['source_urls']
        else:
            record = await request('GET', 'recordInfo', params={'taskId': provider_id})
            if record.get('taskId') != provider_id:
                await store.finish(row, callback_candidate=None, error_code='PROVIDER_TASK_ID_MISMATCH')
                return
            if not row['provider_task_id']:
                if not verified_unknown(row, record):
                    await store.finish(row, callback_candidate=None, error_code='CALLBACK_ASSOCIATION_UNVERIFIED')
                    return
            state = record.get('state')
            if state == 'fail':
                failure = {**failure_details(record), 'attempt_number': row.get('attempt_number', 1)}
                amount = credits(record.get('creditsConsumed'))
                current = {**row, 'credits_consumed': amount, 'failure': failure}
                stop = retry_stop_reason(current, failure)
                if stop is None and row['state'] == 'retry_wait':
                    # Re-read authoritative failure and billing just before the next POST.
                    repaired = None
                    from services.kie_mcp_media_repair import repair_payload, diagnose_image_access
                    diagnosis = None
                    if failure['category'] == 'transient_provider_failure' and not any(
                            attempt.get('media_repaired') for attempt in row.get('attempt_history', [])):
                        diagnosis = await diagnose_image_access(current)
                    if failure['category'] == 'image_fetch_failure' or diagnosis:
                        try:
                            repaired = await repair_payload(current)
                        except Exception:
                            await store.finish(row, state='fail', failure=failure, credits_consumed=amount,
                                               retry_stop_reason='media_repair_failed', error_code='MEDIA_REPAIR_FAILED')
                            return
                        # Repair can take time: recheck billing and failure before reserving the POST.
                        latest = await request('GET', 'recordInfo', params={'taskId': provider_id})
                        if latest.get('taskId') != provider_id or latest.get('state') != 'fail':
                            await store.finish(row, error_code='RECHECK_PROVIDER_STATE')
                            return
                        failure = {**failure_details(latest), 'attempt_number': row.get('attempt_number', 1)}
                        if diagnosis:
                            failure['transport_diagnosis'] = diagnosis
                        current = {**current, 'failure': failure, 'credits_consumed': credits(latest.get('creditsConsumed'))}
                        stop = retry_stop_reason(current, failure)
                        if stop:
                            await store.finish(row, state='fail', failure=failure, credits_consumed=current['credits_consumed'], retry_stop_reason=stop)
                            return
                    retry = await store.begin_retry(current, repaired_payload=repaired)
                    if retry:
                        await submit_retry(retry, request)
                else:
                    await store.finish(row, provider_task_id=provider_id,
                                       state='fail' if stop else 'retry_wait',
                                       error_code='PROVIDER_GENERATION_FAILED', failure=failure,
                                       retry_stop_reason=stop, credits_consumed=amount,
                                       delay_seconds=retry_delay(row.get('attempt_number', 1)) if not stop else 10)
                return
            if state != 'success':
                await store.finish(row, provider_task_id=provider_id, state='running' if state=='generating' else 'waiting', error_code=None)
                return
            raw = record.get('resultJson') or '{}'
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            urls = parsed.get('resultUrls') if isinstance(parsed, dict) else None
            if not isinstance(urls, list) or not urls or not all(isinstance(u,str) and u.startswith('https://') for u in urls):
                await store.finish(row, provider_task_id=provider_id, error_code='PROVIDER_RESULT_UNAVAILABLE')
                return
        changes = {'state': 'success', 'provider_task_id': provider_id, 'source_urls': urls}
        if record:
            changes['credits_consumed'] = credits(record.get('creditsConsumed'))
            # Publish preview now, retaining the worker lease while copying the same generated bytes.
            published = await store.finish(row, release_lease=False, **changes)
            if not published:
                return
            row = published
        emit_alert = False
        delay = 10
        try:
            async with asyncio.timeout(100):
                changes['archived_urls'] = await archiver(row, urls)
            changes.update(storage_state='stored', error_code=None,
                           archive_recovery=recovered_state(row.get('archive_recovery') or {}))
        except Exception as error:
            recovery, delay, emit_alert = failure_state(row.get('archive_recovery') or {}, error)
            logger.warning('kie_mcp_archive_retry | task={} stage={} code={}', str(row['id']),
                           recovery['last_failure']['stage'], recovery['last_failure']['code'])
            changes.update(storage_state='retry', error_code='VIDEO_ARCHIVE_PENDING', archive_recovery=recovery)
        saved = await store.finish(row, delay_seconds=delay, **changes)
        if saved and emit_alert:
            failure = changes['archive_recovery']['last_failure']
            logger.error('KIE_VIDEO_ARCHIVE_ALERT | stage={} code={} task={} | generated video pending storage; no regeneration',
                         failure['stage'], failure['code'], str(row['id']))
    except Exception as error:
        logger.warning('kie_mcp_poll_retry | task={} error_type={}', str(row['id']), type(error).__name__)
        await store.finish(row, error_code='PROVIDER_QUERY_RETRY')


async def worker_loop():
    async def worker():
        while True:
            try:
                require_database_ready()
                row = await store.claim()
                if row:
                    async with asyncio.timeout(150):
                        await advance(row)
                else:
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('kie_mcp_worker_retry | error_type={}', type(error).__name__)
                await asyncio.sleep(10)
    jobs = [asyncio.create_task(worker()) for _ in range(2)]
    try:
        await asyncio.gather(*jobs)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
