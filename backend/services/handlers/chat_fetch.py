"""A single alternate file route for a confirmed, failed chat image order.

The existing chat image lifecycle owns the hold, publication and delivery.
No model re-entry, new child task, credit reservation or automatic resubmission
after an ambiguous dispatch. All side effects are fenced by the child row.
"""
import asyncio
from contextlib import suppress
from datetime import datetime
import os
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from loguru import logger

from core.database_guard import require_database_ready
from services.adapters.base import TaskStatus
from services.adapters.kie.chat_shadow import WINDOW_SECONDS
from services.adapters.kie.client import KieAPIError, KieClient
from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
from services.adapters.kie.models import CreateTaskRequest
from services.adapters.kie.shadow_upload_store import get_overseas_shadow_upload
from services.adapters.types import ModelProvider, ProviderUnavailableError
from services.circuit_breaker import is_provider_available
from services.kie_image_fallback_request import replay_request
from services.kie_image_fallback_service import SUBMIT_SECONDS
from services.kie_mcp_recovery import failure_details

from .chat_image_request import (
    REQUEST_KEY, LIFECYCLE_KEY, validate_single_image_request, verify_frozen_request,
)
from .chat_fetch_ledger import transition


def applies(task):
    snap = (task.get('request_params') or {}).get(REQUEST_KEY) or {}
    origin = snap.get('origin') or {}
    return (task.get('type') == 'image' and snap.get('model') in IMAGE_MODEL_CONFIGS
            and task.get('model_id') == snap['model'] and snap.get('mode') == 'image_to_image'
            and bool(snap.get('references')) and origin.get('destination') is None
            and bool(origin.get('parent_task_id') and origin.get('tool_call_id')))


def enabled():
    return os.getenv('KIE_IMAGE_FETCH_FALLBACK_ENABLED', '').lower() in {'true', '1', 'on', 'yes'}


def fetch_failed(payload):
    if payload['status'] != 'failed' or str(payload.get('fail_code')) != '400':
        return False
    return failure_details({'failCode': '400', 'failMsg': payload.get('error')})['category'] == 'image_fetch_failure'


async def _step(worker, task, action, **kwargs):
    outcome = await transition(worker, task, action, **kwargs)
    if outcome == 'settling':
        await worker.finish_with_lock(await worker.refresh(task))
    return outcome


async def timeout(worker, task):
    return await _step(worker, task, 'timeout', seconds=worker.settings.chat_image_uncertain_timeout_seconds)


async def record(worker, task, result, payload):
    if (not task.get('external_task_id') or result.task_id != task['external_task_id']
            or result.status not in (TaskStatus.SUCCESS, TaskStatus.FAILED)):
        return
    state = task['request_params'][LIFECYCLE_KEY]
    if result.status == TaskStatus.FAILED and (
            getattr(result, '_chat_recovery_conflict', False) or getattr(result, 'image_urls', None)
            or getattr(result, 'credits_consumed', 0) or getattr(result, 'cost_usd', 0)):
        logger.warning('CHAT_FETCH_CONFLICT awaiting consistent provider evidence')
        return await _step(worker, task, 'conflict', seconds=worker.settings.chat_image_uncertain_timeout_seconds)
    if result.status == TaskStatus.FAILED and str(result.fail_code) == 'TIMEOUT':
        return await timeout(worker, task)
    if (state['phase'] == 'accepted' and not state.get('chat_fetch') and enabled()
            and fetch_failed(payload)):
        if await _step(worker, task, 'wait', payload=payload, window=WINDOW_SECONDS) == 'waiting':
            await advance(worker, await worker.refresh(task))
        return
    await _step(worker, task, 'result', payload=payload)


def _original(adapter, snapshot, urls):
    # Rebuild the source request without invoking the provider. Never accept a
    # Redis payload as an instruction to change text, model, price or order.
    args = adapter._build_input_params(prompt=snapshot['prompt'], image_urls=urls,
        size=snapshot['aspect_ratio'], output_format=snapshot['output_format'],
        resolution=snapshot['resolution'])
    if 'background' in snapshot:
        args['background'] = snapshot['background']
    return CreateTaskRequest(model=snapshot['model'], input=args)


def prepare(adapter, snapshot, urls, cache, callback):
    original = _original(adapter, snapshot, urls)
    if (cache.get('request') != original.model_dump(mode='json', exclude={'callBackUrl'})
            or cache.get('source_urls') != KieClient._extract_shadow_image_urls(original)):
        raise ValueError('Unbound chat shadow')
    staged = cache['staged_urls']
    if len(set(staged)) != len(staged):
        raise ValueError('Ambiguous chat shadow')
    for url in staged:
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.fragment or url in cache['source_urls']):
            raise ValueError('Invalid staged URL')
    return replay_request({'model_id': snapshot['model']}, cache, callback)


async def _sources(worker, task):
    from services.detail_page_generation import image_resolver
    snap = task['request_params'][REQUEST_KEY]
    verify_frozen_request(snap)
    origin = snap['origin']
    owner = SimpleNamespace(db=worker.scoped(task), user_id=task['user_id'],
        workspace_user_id=origin['workspace_owner_id'], org_id=task.get('org_id'),
        context_scope=origin['context_scope'], conversation_id=task['conversation_id'],
        resource_manifest=None, execution_mode='interactive')
    fields = {k: snap[k] for k in ('mode', 'prompt', 'model', 'aspect_ratio', 'resolution',
                                    'output_format', 'background') if k in snap}
    current = validate_single_image_request(fields, len(snap['references']))
    if any(current[k] != snap[k] for k in ('model','estimated_credits','estimated_provider_credits','num_images')):
        raise ValueError('Chat image price changed')
    resolver = image_resolver(owner, origin)
    await asyncio.to_thread(resolver.verify, snap['references'])
    return [resolver.files.files.get_cdn_url(ref['workspace_path']) for ref in snap['references']]


async def _restage(worker, task, recovery, cache):
    """Only recover an interrupted byte transfer. No call to createTask here."""
    from services.adapters.factory import create_image_adapter
    from services.adapters.kie import chat_shadow
    first = recovery['original']
    token = await chat_shadow.claim_missing(first)
    if not token:
        return
    adapter = None
    try:
        snapshot = task['request_params'][REQUEST_KEY]
        urls = await _sources(worker, task)
        adapter = create_image_adapter(snapshot['model'])
        request = _original(adapter, snapshot, urls)
        if cache and (cache.get('request') != request.model_dump(mode='json', exclude={'callBackUrl'})
                      or cache.get('source_urls') != KieClient._extract_shadow_image_urls(request)):
            return await _step(worker, task, 'fail')
        require_database_ready()
        if await _step(worker, task, 'restage') != 'restaging':
            return
        hashes = [ref['content_sha256'] for ref in snapshot['references']]
        await chat_shadow.restage(adapter.client, request, first, hashes,
                                  recovery['deadline'] - time.time(), token=token)
    except ProviderUnavailableError:
        return
    except (ValueError, TypeError, KeyError, PermissionError, FileNotFoundError) as exc:
        logger.warning('CHAT_FETCH_INVALID stage=restage error_type={}', type(exc).__name__)
        await _step(worker, task, 'fail')
    finally:
        with suppress(Exception):
            await chat_shadow.release_missing(first, token)
        if adapter is not None:
            with suppress(Exception):
                await adapter.close()


async def advance(worker, task):
    from services.adapters.factory import create_image_adapter
    from .image_handler import ImageHandler
    params = task['request_params']
    state = params[LIFECYCLE_KEY]
    recovery = state.get('chat_fetch') or {}
    if state['phase'] != 'accepted':
        return
    if recovery.get('phase') == 'sending':
        if time.time() >= recovery['send_deadline']:
            await timeout(worker, task)
        return
    if recovery.get('phase') != 'waiting':
        return
    snap = params[REQUEST_KEY]
    if not enabled() or not applies(task) or recovery['original'] != task['external_task_id']:
        return await _step(worker, task, 'fail')
    key = recovery['original'] + (':resume' if recovery.get('restaged') else '')
    cache = await get_overseas_shadow_upload(key)
    accepted = datetime.fromisoformat(state['accepted_at'].replace('Z','+00:00')).timestamp()
    if not cache or cache.get('status') == 'pending' or not is_provider_available(ModelProvider.KIE):
        now = time.time()
        if now >= min(accepted + WINDOW_SECONDS, recovery['deadline']):
            await _step(worker, task, 'fail')
        elif (not recovery.get('restaged') and (not cache or cache.get('status') == 'pending')
              and now >= accepted + 12 and recovery['deadline'] - now >= 12
              and os.getenv(KieClient.SHADOW_OVERSEAS_PROXY_ENV) and is_provider_available(ModelProvider.KIE)):
            await _restage(worker, task, recovery, cache)
        return
    if (cache.get('status') != 'ready' or not isinstance(cache.get('updated_at'), (float,int))
            or not accepted - 5 <= cache['updated_at'] <= min(time.time()+5, accepted + WINDOW_SECONDS)
            or time.time() >= recovery['dispatch_deadline']):
        return await _step(worker, task, 'fail')
    adapter = None
    try:
        try:
            urls = await _sources(worker, task)
            adapter = create_image_adapter(snap['model'])
            callback = ImageHandler(worker.scoped(task))._build_callback_url('kie')
            request = prepare(adapter, snap, urls, cache, callback)
        except ProviderUnavailableError:
            return
        except (ValueError, TypeError, KeyError, PermissionError, FileNotFoundError) as exc:
            logger.warning('CHAT_FETCH_INVALID stage=prepare error_type={}', type(exc).__name__)
            return await _step(worker, task, 'fail')
        require_database_ready()
        if await _step(worker, task, 'send', seconds=SUBMIT_SECONDS) != 'sending':
            return
        try:
            require_database_ready()
            if not enabled() or not is_provider_available(ModelProvider.KIE):
                return await _step(worker, task, 'reject')
            async with asyncio.timeout(SUBMIT_SECONDS):
                receipt = await adapter.submit_prepared_fallback(request, strict=True)
        except Exception as exc:
            logger.warning('CHAT_FETCH_SUBMISSION error_type={}', type(exc).__name__)
            if isinstance(exc, KieAPIError) and getattr(exc, 'definitive_rejection', False):
                return await _step(worker, task, 'reject')
        else:
            if await _step(worker, task, 'bind', new_id=receipt.task_id) == 'submitted':
                return
        await _step(worker, task, 'unknown', seconds=worker.settings.chat_image_uncertain_timeout_seconds)
    finally:
        if adapter is not None:
            with suppress(Exception):
                await adapter.close()
