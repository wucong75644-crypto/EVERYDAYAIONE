"""Chat-only staging. A transmission retry here can only upload file bytes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from weakref import WeakValueDictionary

import httpx
from loguru import logger

from core.redis import RedisClient
from . import shadow_upload_store as store
from .client import KieClient
from .models import CreateTaskRequest

WINDOW_SECONDS = 120
# Leave time for the final Redis write (the shared store caps each write at 3s).
_CACHE_RESERVE = 4
_ATTEMPT_SECONDS = 52
_LARGE_BYTES = 500_000
_LARGE_ATTEMPT_SECONDS = 100
_MIN_RETRY_SECONDS = 12
_RETRY_DELAY = 0.25
# Concurrent files share one transport. Bound each request independently below.
_UPLOAD_TIMEOUT = httpx.Timeout(connect=8, pool=5, write=_LARGE_ATTEMPT_SECONDS, read=_LARGE_ATTEMPT_SECONDS)
_PER_ORDER = 2
_PER_LOOP = 2
_jobs: set[asyncio.Task] = set()
_limits: WeakValueDictionary = WeakValueDictionary()


_LEASE_SECONDS = 15
_RENEW_SECONDS = 5
_leases = {}


def _key(task_id):
    return "chat-shadow:" + task_id


async def _renew(task_id, token):
    try:
        async with asyncio.timeout(WINDOW_SECONDS):
            while True:
                await asyncio.sleep(_RENEW_SECONDS)
                async with asyncio.timeout(3):
                    if not await RedisClient.extend_lock(_key(task_id), token, timeout=_LEASE_SECONDS):
                        return
    except Exception as exc:
        logger.warning("CHAT_SHADOW_LEASE_LOST error={}", type(exc).__name__)


async def release_missing(task_id, token):
    lease = _leases.pop((task_id, token), None)
    if lease:
        heartbeat, _ = lease
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
    try:
        async with asyncio.timeout(2):
            await RedisClient.release_lock(_key(task_id), token)
    except Exception as exc:
        logger.warning("CHAT_SHADOW_RELEASE_ERROR error={}", type(exc).__name__)


async def claim_missing(task_id):
    """Use a strict read: the normal cache API masks Redis failures as misses."""
    token = None
    try:
        async with asyncio.timeout(3):
            token = await RedisClient.acquire_lock(_key(task_id), timeout=_LEASE_SECONDS)
            if not token:
                return None
            redis = await RedisClient.get_client()
            payload = await redis.get(store._cache_key(task_id))
            if payload is not None and json.loads(payload).get("status") != "pending":
                return None
            _leases[task_id, token] = (asyncio.create_task(_renew(task_id, token)), asyncio.current_task())
            return token
    except Exception as exc:
        logger.warning("CHAT_SHADOW_LEASE_ERROR error={}", type(exc).__name__)
        return None
    finally:
        if token and (task_id, token) not in _leases:
            await release_missing(task_id, token)


async def _owns(task_id, token):
    # A suspended process can outlive its heartbeat. Fence work and final writes
    # with a fresh token check even when the heartbeat has not run again yet.
    try:
        async with asyncio.timeout(1):
            return await RedisClient.extend_lock(_key(task_id), token, timeout=_LEASE_SECONDS)
    except Exception:
        return False


async def _guarded(client, task_id, token, data, deadline, *, resume=False):
    lease = _leases.get((task_id, token))
    if not lease or lease[0].done():
        return
    heartbeat, _ = lease
    cache_id = task_id + ":resume" if resume else task_id
    if resume and not await _owns(task_id, token):
        return
    transfer = asyncio.create_task(_stage(client, cache_id, *data, deadline, task_id, token))
    try:
        await asyncio.wait((heartbeat, transfer), return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not transfer.done():
            transfer.cancel()
        await asyncio.gather(transfer, return_exceptions=True)


async def _original(client, task_id, data, deadline):
    token = await claim_missing(task_id)
    if token:
        try:
            await _guarded(client, task_id, token, data, deadline)
        finally:
            await release_missing(task_id, token)


async def restage(client, request, task_id, hashes, remaining, *, token=None):
    """Only an existing rescue lease can write the separate recovery cache."""
    if not math.isfinite(remaining) or remaining < 12:
        return
    if not token:
        token = next((t for (key, t), (_, owner) in _leases.items()
                      if key == task_id and owner is asyncio.current_task()), None)
    if not token or (task_id, token) not in _leases:
        return
    deadline = asyncio.get_running_loop().time() + min(remaining, WINDOW_SECONDS)
    data = _capture(client, request, hashes)
    if data:
        await _guarded(client, task_id, token, data, deadline, resume=True)


def _capture(client, request, hashes):
    """Capture the exact first request before the adapter can be closed or reused."""
    urls = client._extract_shadow_image_urls(request)
    if not urls:
        return
    snapshot = request.model_dump(mode="json", exclude={"callBackUrl"})
    refs = [url for k in client.SHADOW_IMAGE_INPUT_KEYS for url in (request.input.get(k) or [])]
    expected = dict(zip(refs, hashes)) if all(isinstance(url, str) for url in refs) else {}
    valid = (len(refs) == len(hashes) and list(expected) == urls
             and all(expected[url] == digest for url, digest in zip(refs, hashes)))
    return urls, expected if valid else {}, snapshot


def schedule(client: KieClient, request: CreateTaskRequest, task_id: str, hashes: list[str]) -> None:
    data = _capture(client, request, hashes)
    if not data:
        return
    loop = asyncio.get_running_loop()
    job = loop.create_task(_original(client, task_id, data, loop.time() + WINDOW_SECONDS))
    # Client lifetime is shorter than staging. Keep a process reference through completion.
    _jobs.add(job)
    job.add_done_callback(_jobs.discard)
    client._shadow_upload_tasks.add(job)
    job.add_done_callback(client._shadow_upload_tasks.discard)


async def _check_http(response: httpx.Response) -> None:
    response.raise_for_status()


def _transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {408, 502, 503, 504}
    return isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.NetworkError,
                            httpx.RemoteProtocolError))


async def _transfer(client, download, upload, url, digest, label, index, *, transfer_deadline, owner, token):
    stage = "download"
    attempt = 1
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        content, mime = await client._download_shadow_image(download, url)
        if not content or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("reference changed")
        mime = client._resolve_shadow_content_type(url, mime)
        filename = client._build_shadow_file_name(url, mime)
        logger.info("CHAT_SHADOW_DOWNLOADED order={} item={} bytes={} elapsed_ms={}",
                    label, index, len(content), int((loop.time() - start) * 1000))
        stage = "upload"
        start = loop.time()
        limit = _LARGE_ATTEMPT_SECONDS if len(content) >= _LARGE_BYTES else _ATTEMPT_SECONDS
        for attempt in (1, 2):
            now = loop.time()
            if now >= transfer_deadline:
                raise TimeoutError("staging window expired")
            try:
                async with asyncio.timeout_at(min(transfer_deadline, now + limit)):
                    staged = await client.upload_image_bytes(upload, content, mime, filename)
                break
            except Exception as exc:
                if (attempt == 2 or not _transient(exc)
                        or transfer_deadline - loop.time() < _RETRY_DELAY + _MIN_RETRY_SECONDS):
                    raise
                await asyncio.sleep(_RETRY_DELAY)
                # The lease and the remaining time can both change during backoff.
                if not await _owns(owner, token) or transfer_deadline - loop.time() < _MIN_RETRY_SECONDS:
                    raise
                logger.warning("CHAT_SHADOW_RETRY order={} item={} stage=upload error={} elapsed_ms={}",
                               label, index, type(exc).__name__, int((loop.time() - start) * 1000))
        logger.info("CHAT_SHADOW_READY order={} item={} attempts={} bytes={} elapsed_ms={}",
                    label, index, attempt, len(content), int((loop.time() - start) * 1000))
        return staged
    except (Exception, asyncio.CancelledError) as exc:
        logger.warning("CHAT_SHADOW_ERROR order={} item={} stage={} attempt={} error={} elapsed_ms={}",
                       label, index, stage, attempt, type(exc).__name__, int((loop.time() - start) * 1000))
        raise


async def _stage(client, task_id, urls, expected, snapshot, deadline, owner, token):
    loop = asyncio.get_running_loop()
    label = hashlib.sha256(task_id.encode()).hexdigest()[:12]
    proxy = os.getenv(client.SHADOW_OVERSEAS_PROXY_ENV)
    stage = "configuration"
    try:
        if not proxy or not expected:
            stage = "missing_proxy" if not proxy else "invalid_references"
            raise ValueError(stage)
        transfer_deadline = deadline - _CACHE_RESERVE
        async with asyncio.timeout_at(transfer_deadline):
            stage = "pending"
            await store.save_overseas_shadow_upload_status(task_id, "pending", urls, snapshot)
            stage = "transport"
            per_order = asyncio.Semaphore(_PER_ORDER)
            shared = _limits.setdefault(loop, asyncio.Semaphore(_PER_LOOP))
            async with (
                httpx.AsyncClient(timeout=client.SHADOW_DOWNLOAD_TIMEOUT, follow_redirects=True,
                                  trust_env=True) as download,
                httpx.AsyncClient(timeout=_UPLOAD_TIMEOUT, proxy=proxy, trust_env=False,
                                  headers={"Authorization": f"Bearer {client.api_key}"},
                                  event_hooks={"response": [_check_http]}) as upload,
            ):
                async def send(i, url):
                    async with per_order, shared:
                        return await _transfer(client, download, upload, url, expected[url], label, i,
                                               transfer_deadline=transfer_deadline, owner=owner, token=token)

                async with asyncio.TaskGroup() as group:
                    jobs = [group.create_task(send(i, url)) for i, url in enumerate(urls)]
                staged = [job.result() for job in jobs]
                if len(set(staged)) != len(staged):
                    raise ValueError("ambiguous staging result")
        stage = "publish"
        async with asyncio.timeout_at(deadline):
            if not await _owns(owner, token):
                return
            if not await store.save_overseas_shadow_upload_urls(task_id, urls, staged, snapshot):
                raise RuntimeError("cache write failed")
        logger.info("CHAT_SHADOW_COMPLETE order={} files={}", label, len(urls))
    except Exception as exc:
        logger.warning("CHAT_SHADOW_FAILED order={} stage={} error={}", label, stage, type(exc).__name__)
        try:
            async with asyncio.timeout_at(deadline):
                if not await _owns(owner, token):
                    return
                await store.save_overseas_shadow_upload_status(task_id, "failed", urls, snapshot)
        except Exception as error:
            logger.warning("CHAT_SHADOW_CACHE_ERROR order={} error={}", label, type(error).__name__)
