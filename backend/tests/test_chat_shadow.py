"""Isolated KIE staging tests. No real outbound transport, generation call or Redis."""
import asyncio
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.adapters.kie import chat_shadow as shadow
from services.adapters.kie.client import KieClient
from services.adapters.kie.models import CreateTaskRequest
from services.kie_image_fallback_request import replay_request

MODEL = "gpt-image-2-5-sunburst-image-to-image"
PROXY = "http://proxy.invalid:8121"
A, B = "https://cdn.invalid/a.png", "https://cdn.invalid/b.png"


def submit(sim, urls=(A,), hashes=None, order="sample"):
    request = CreateTaskRequest(model=MODEL, callBackUrl="https://callback.invalid",
                                input={"prompt": "saved", "input_urls": list(urls)})
    shadow.schedule(sim.client, request, order,
                    hashes if hashes is not None else [sha256(url.encode()).hexdigest() for url in urls])
    return request


async def wait(sim):
    await asyncio.gather(*sim.client._shadow_upload_tasks)
    return await shadow.store.get_overseas_shadow_upload("sample")


@pytest.fixture
async def sim(monkeypatch):
    redis = {}
    state = SimpleNamespace(client=KieClient("isolated"), downloads=[], uploads=[], faults=[], options=[],
                            blocked=False, barrier=asyncio.Event(), inflight=0, high=0)

    async def set_cache(key, value, ex, nx=False):
        if nx:
            assert ex == 15
            if key in redis:
                return False
        redis[key] = value
        return True

    async def check_token(script, numkeys, key, token, *args):
        if redis.get(key) != token:
            return 0
        if args:
            assert args == (15,)
            state.renewed.set()
        else:
            del redis[key]
        return 1

    state.redis = redis
    state.renewed = asyncio.Event()

    async def get_cache(key):
        return redis.get(key)

    db = SimpleNamespace(set=set_cache, get=get_cache, eval=check_token)
    monkeypatch.setattr(shadow.store, "get_redis", AsyncMock(return_value=db))
    monkeypatch.setattr(shadow.RedisClient, "get_client", AsyncMock(return_value=db))
    monkeypatch.setenv(state.client.SHADOW_OVERSEAS_PROXY_ENV, PROXY)
    real_client = httpx.AsyncClient

    async def handle(req):
        if req.method == "GET":
            assert req.url.host == "cdn.invalid" and "Authorization" not in req.headers
            state.downloads.append(str(req.url))
            return httpx.Response(200, content=str(req.url).encode(), headers={"Content-Type": "image/png"})
        assert str(req.url) == state.client.FILE_STREAM_UPLOAD_ENDPOINT
        assert req.method == "POST" and req.headers["Authorization"] == "Bearer isolated"
        url = next(url for url in state.downloads if url.encode() in req.content)
        state.uploads.append(url)
        state.inflight += 1
        state.high = max(state.high, state.inflight)
        try:
            if state.blocked:
                await state.barrier.wait()
            if state.faults:
                error = state.faults.pop(0)
                if isinstance(error, Exception):
                    raise error
                return httpx.Response(error)
            if url == A:
                await asyncio.sleep(0.01)
            return httpx.Response(200, json={"success": True, "code": 200,
                                             "data": {"downloadUrl": url.replace("cdn.", "staged.")}})
        finally:
            state.inflight -= 1

    def adapter(**kwargs):
        state.options.append(dict(kwargs))
        kwargs.pop("proxy", None)
        return real_client(**kwargs, transport=httpx.MockTransport(handle))

    monkeypatch.setattr(httpx, "AsyncClient", adapter)
    yield state
    pending = list(state.client._shadow_upload_tasks)
    for job in pending:
        job.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def test_precise_mapping_and_snapshot_after_close(sim):
    req = submit(sim, [A, B, A])
    req.input["prompt"] = "mutated"
    await sim.client.close()
    record = await wait(sim)
    assert record["status"] == "ready"
    assert record["source_urls"] == [A, B]
    assert sim.downloads == sim.uploads == [A, B] and sim.high == 2
    assert record["request"] == {"model": MODEL, "input": {"prompt": "saved", "input_urls": [A, B, A]}}
    replay = replay_request({"model_id": MODEL}, record, None)
    assert replay.input["input_urls"] == [url.replace("cdn.", "staged.") for url in [A, B, A]]
    download, upload = sim.options
    assert "proxy" not in download and download["trust_env"]
    assert upload["proxy"] == PROXY and not upload["trust_env"]
    assert 0 < upload["timeout"].read < shadow.WINDOW_SECONDS
    assert 0 < upload["timeout"].write < shadow.WINDOW_SECONDS


@pytest.mark.parametrize("fault", [httpx.ReadTimeout("slow"), httpx.ReadError("disconnect"), 502])
async def test_staging_retries_bytes_only(sim, fault):
    sim.faults = [fault]
    submit(sim)
    assert (await wait(sim))["status"] == "ready"
    assert sim.downloads == [A] and sim.uploads == [A, A]


@pytest.mark.parametrize("faults,attempts", [([403], 1), ([400], 1), ([503, 503], 2), ([200], 1)])
async def test_failure_no_partial_or_unbounded_retry(sim, faults, attempts):
    sim.faults = faults
    submit(sim)
    record = await wait(sim)
    assert record["status"] == "failed" and "staged_urls" not in record
    assert len(sim.uploads) == attempts


@pytest.mark.parametrize("hashes", [[], ["wrong"], ["aaa", "bbb"]])
async def test_mismatched_content_or_duplicate_mapping(sim, hashes):
    submit(sim, [A, A] if len(hashes) == 2 else [A], hashes)
    assert (await wait(sim))["status"] == "failed"
    assert not sim.uploads


async def test_missing_proxy_no_network(sim, monkeypatch):
    monkeypatch.delenv(sim.client.SHADOW_OVERSEAS_PROXY_ENV)
    submit(sim)
    assert (await wait(sim))["status"] == "failed"
    assert not sim.options


async def test_one_clock_includes_queue_and_all_uploads(sim, monkeypatch):
    sim.blocked = True
    monkeypatch.setattr(shadow, "WINDOW_SECONDS", shadow._CACHE_RESERVE + 0.1)
    for order in ["sample", "two", "three"]:
        submit(sim, [A, B], order=order)
    assert (await asyncio.wait_for(wait(sim), 1))["status"] == "failed"
    assert sim.high == 2 and sim.inflight == 0 and len(sim.uploads) == 2
    assert not shadow._jobs


async def test_cancelled_staging_never_publishes_partial_results(sim):
    sim.blocked = True
    submit(sim, [A, B])
    async with asyncio.timeout(1):
        while not sim.uploads:
            await asyncio.sleep(0)
    job, = sim.client._shadow_upload_tasks
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert (await wait(sim))["status"] == "pending"
    assert sim.inflight == 0


async def test_failure_to_persist_urls_does_not_report_ready(sim, monkeypatch):
    write = AsyncMock(return_value=False)
    monkeypatch.setattr(shadow.store, "save_overseas_shadow_upload_urls", write)
    submit(sim)
    assert (await wait(sim))["status"] == "failed"
    write.assert_awaited_once()
    assert sim.uploads == [A]


@pytest.mark.parametrize("mode", ["chat", "init_failure", "legacy", "detail"])
async def test_adapter_handoff_keeps_original_receipt_and_wire_contract(sim, monkeypatch, mode):
    from unittest.mock import Mock
    from services.adapters.kie.image_adapter import KieImageAdapter
    from services.adapters.kie.models import CreateTaskResponse

    submit_once = AsyncMock(return_value=CreateTaskResponse(code=200, msg="ok", data={"taskId": "sample"}))
    monkeypatch.setattr(sim.client, "create_task_once", submit_once)
    old_route = Mock()
    monkeypatch.setattr(sim.client, "_schedule_shadow_upload", old_route)
    original = shadow.schedule
    hook = Mock(wraps=original)
    monkeypatch.setattr(shadow, "schedule", hook)
    params = {"_chat_image_single_submit": True}
    if mode == "legacy":
        params = {"_legacy_single_submit": True}
    elif mode != "detail":
        params["_chat_reference_hashes"] = [sha256(A.encode()).hexdigest()]
    if mode == "init_failure":
        hook.side_effect = RuntimeError("synthetic")
    adapter = KieImageAdapter(sim.client, MODEL)
    result = await adapter.generate(prompt="saved", image_urls=[A], resolution="1K", size="1:1",
                                    output_format="png", callback_url="https://callback.invalid",
                                    wait_for_result=False, **params)
    await adapter.close()
    assert result.task_id == "sample"
    submit_once.assert_awaited_once()
    req = submit_once.await_args.args[0]
    assert req.callBackUrl == "https://callback.invalid"
    assert req.input == dict(prompt="saved", resolution="1K", aspect_ratio="1:1", input_urls=[A])
    if mode in {"legacy", "detail"}:
        old_route.assert_called_once_with(req, task_id="sample")
        hook.assert_not_called()
        assert not sim.options
        return
    old_route.assert_not_called()
    hook.assert_called_once_with(sim.client, req, "sample", params["_chat_reference_hashes"])
    record = await wait(sim)
    if mode == "init_failure":
        assert record is None and not sim.options
    else:
        assert record["request"] == req.model_dump(mode="json", exclude={"callBackUrl"})
        assert record["staged_urls"] == [A.replace("cdn.", "staged.")]
        assert sim.uploads == [A]


async def test_exclusive_lease_renewal_and_recovery_after_cancellation(sim, monkeypatch):
    monkeypatch.setattr(shadow, "_RENEW_SECONDS", 0.02)
    sim.blocked = True
    req = submit(sim)
    await asyncio.wait_for(sim.renewed.wait(), 1)
    assert not await shadow.claim_missing("sample")
    job, = sim.client._shadow_upload_tasks
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert (await wait(sim))["status"] == "pending"
    token = await shadow.claim_missing("sample")
    assert token
    try:
        sim.blocked = False
        await shadow.restage(sim.client, req, "sample", [sha256(A.encode()).hexdigest()], 30, token=token)
        assert (await wait(sim))["status"] == "pending"
        record = await shadow.store.get_overseas_shadow_upload("sample:resume")
        assert record["status"] == "ready"
        assert record["request"] == req.model_dump(mode="json", exclude={"callBackUrl"})
    finally:
        await shadow.release_missing("sample", token)
    assert not shadow._leases


async def test_expired_owner_cannot_overwrite_replacement(sim, monkeypatch):
    monkeypatch.setattr(shadow, "_RENEW_SECONDS", 0.02)
    sim.blocked = True
    submit(sim)
    await asyncio.wait_for(sim.renewed.wait(), 1)
    key = "lock:" + shadow._key("sample")
    sim.redis[key] = "other"
    assert (await asyncio.wait_for(wait(sim), 1))["status"] == "pending"
    assert sim.redis[key] == "other" and sim.inflight == 0
    assert not shadow._leases


@pytest.mark.parametrize("state", ["ready", "failed", "invalid", "unavailable"])
async def test_claim_never_treats_corruption_or_errors_as_loss(sim, state, monkeypatch):
    redis = await shadow.RedisClient.get_client()
    if state == "unavailable":
        monkeypatch.setattr(redis, "get", AsyncMock(side_effect=OSError()))
    else:
        sim.redis[shadow.store._cache_key("sample")] = '{"status":"' + state + '"}'
    assert not await shadow.claim_missing("sample")
    assert not shadow._leases and "lock:" + shadow._key("sample") not in sim.redis


async def test_recovery_without_budget_or_valid_token_cannot_send(sim):
    req = CreateTaskRequest(model=MODEL, input={"input_urls": [A]})
    token = await shadow.claim_missing("sample")
    assert token
    try:
        for remaining, owner in [(11, token), (float("nan"), token), (60, "wrong")]:
            await shadow.restage(sim.client, req, "sample", [sha256(A.encode()).hexdigest()],
                                 remaining, token=owner)
    finally:
        await shadow.release_missing("sample", token)
    assert not sim.options


async def test_stale_owner_cannot_publish_before_next_heartbeat(sim):
    sim.blocked = True
    submit(sim)
    async with asyncio.timeout(1):
        while not sim.uploads:
            await asyncio.sleep(0)
    key = "lock:" + shadow._key("sample")
    sim.redis[key] = "replacement"
    sim.barrier.set()
    assert (await wait(sim))["status"] == "pending"
    assert sim.redis[key] == "replacement"
