"""Large desktop chat requests. Disposable Redis socket, no external provider."""
import asyncio
import json
from multiprocessing import get_context
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from services import desktop_chat_capacity as capacity
from services.desktop_inference import InferenceError
from tests import test_desktop_chat as chat
from tests.test_desktop_multimodal import enable, image
from tests.test_xl_cache_policy import isolated  # noqa: F401

system = chat.system
MIB = 1 << 20


@pytest.fixture
def memory(monkeypatch):
    monkeypatch.setattr("services.desktop_chat_media.low_memory", lambda: False)
    monkeypatch.setattr(capacity, "available_mib", lambda: 2048)


@pytest.fixture
async def client(system, isolated, memory):
    enable(system)
    # Keep Redis I/O and ASGI on this test loop, not the TestClient portal loop.
    headers = {k: system.client.headers[k] for k in ("Authorization", "X-Org-Id")}
    headers["Content-Type"] = "application/json"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=system.client.app),
        base_url="http://isolated.invalid", headers=headers,
    ) as http:
        yield http


def _body(size, *, stream=False, attachment=None):
    # Pad outside JSON for exact byte boundaries independent of model token limits.
    content = [attachment, {"type": "text", "text": "describe"}] if attachment else "request end"
    data = json.dumps(dict(model="xl-chat", stream=stream, messages=[
        dict(role="user", content=content),
    ])).encode()
    return data.ljust(size)


async def _post(client, data, **headers):
    return await client.post(chat.PATH, content=data, headers={
        "Idempotency-Key": str(uuid4()), **headers,
    })


def _error(response, status, code):
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["X-Request-Id"] == response.json()["request_id"]
    if status == 503:
        assert response.headers["Retry-After"] == "3"


async def _can_reenter():
    scope = {}
    await capacity.acquire(scope, "employee")
    await capacity.release(scope)


@pytest.mark.parametrize("size,stream", [(4 * MIB + 1, False), (8 * MIB, True)])
async def test_body_boundaries_release_after_success(client, system, size, stream):
    result = await _post(client, _body(size, stream=stream))
    assert result.status_code == 200
    if stream:
        assert result.text.rstrip().endswith("data: [DONE]")
    assert len(system.posted) == 1
    assert system.ledger.finish.call_count == 1
    await _can_reenter()


async def test_unpadded_history_is_not_truncated(client, system):
    text = "ab " * 500_000
    messages = [dict(role=role, content=text + role) for role in ("user", "assistant", "user")]
    data = json.dumps(dict(model="xl-chat", messages=messages)).encode()
    assert 4 * MIB < len(data) < 8 * MIB
    response = await _post(client, data)
    assert response.status_code == 200
    assert system.posted[0]["messages"] == messages
    await _can_reenter()


@pytest.mark.parametrize("case", ["large", "image", "video", "malformed", "understated"])
async def test_invalid_before_reserve(client, system, case):
    headers = {}
    if case == "large":
        data = _body(8 * MIB + 1)
    elif case == "malformed":
        data = b"{" + b" " * (4 * MIB)
    elif case == "understated":
        data = _body(4 * MIB + 1)
        headers["Content-Length"] = str(4 * MIB)
    else:
        video = dict(type="video_url", video_url={"url": "data:video/mp4;base64,AA=="})
        part = image() if case == "image" else video
        data = _body(4 * MIB + 1, attachment=part)
    _error(await _post(client, data, **headers), 400, "invalid_request")
    assert not system.posted
    system.ledger.reserve.assert_not_called()
    await _can_reenter()


async def test_low_memory_only_blocks_large_chat(client, system, monkeypatch):
    monkeypatch.setattr(capacity, "available_mib", lambda: 1535)
    _error(await _post(client, _body(4 * MIB + 1)), 503, "media_capacity")
    system.ledger.reserve.assert_not_called()
    assert not system.posted
    assert (await _post(client, _body(4 * MIB, attachment=image()))).status_code == 200
    assert len(system.posted) == 1


async def test_employee_limit_rejects_before_body(client, system):
    first = {}
    await capacity.acquire(first, "employee")
    reads = []

    async def blocked():
        reads.append(1)
        yield b"{}"

    try:
        for _ in range(2):
            response = await _post(client, blocked(), **{"Content-Length": str(4 * MIB + 1)})
            _error(response, 503, "media_capacity")
        assert not reads and not system.posted
        system.ledger.reserve.assert_not_called()
    finally:
        await capacity.release(first)
    assert (await _post(client, _body(4 * MIB + 1))).status_code == 200


async def test_abort_during_receive_releases_slot(client, system):
    entered = asyncio.Event()

    async def stalled():
        entered.set()
        await asyncio.Event().wait()
        yield b"{}"

    pending = asyncio.create_task(_post(client, stalled(), **{"Content-Length": str(4 * MIB + 1)}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(InferenceError) as error:
            await capacity.acquire({}, "employee")
        assert error.value.code == "media_capacity"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert not system.posted
    system.ledger.reserve.assert_not_called()
    await _can_reenter()


async def test_upstream_error_releases_slot(client, system):
    system.status = 400
    system.error_body = {"error": {"code": "InvalidParameter"}}
    assert (await _post(client, _body(4 * MIB + 1))).status_code == 502
    assert len(system.posted) == 1
    await _can_reenter()


async def test_redis_unavailable_fails_closed(client, system, monkeypatch):
    monkeypatch.setattr("core.redis.RedisClient.get_client", AsyncMock(side_effect=ConnectionError))
    _error(await _post(client, _body(4 * MIB + 1)), 503, "media_capacity")
    assert not system.posted
    system.ledger.reserve.assert_not_called()


@pytest.mark.parametrize("mib,slots", [(1535, 0), (1536, 1), (2047, 1), (2048, 2)])
async def test_concurrent_admission_and_release(isolated, monkeypatch, mib, slots):
    monkeypatch.setattr(capacity, "available_mib", lambda: mib)
    scopes = [{} for _ in range(24)]
    results = await asyncio.gather(*(
        capacity.acquire(scope, f"user-{i}") for i, scope in enumerate(scopes)
    ), return_exceptions=True)
    assert results.count(None) == slots
    assert all(r is None or (isinstance(r, InferenceError) and r.code == "media_capacity") for r in results)
    for scope in scopes:
        await capacity.release(scope)
    if slots:
        await _can_reenter()


async def test_stale_release_cannot_free_new_lease(isolated, memory):
    first, second = {}, {}
    await capacity.acquire(first, "employee")
    stale = first.copy()
    await capacity.release(first)
    await capacity.acquire(second, "employee")
    await capacity.release(stale)
    with pytest.raises(InferenceError) as error:
        await capacity.acquire({}, "employee")
    assert error.value.code == "media_capacity"
    await capacity.release(second)
    await _can_reenter()


def _worker(socket, barrier, sender):
    async def run():
        async with Redis(unix_socket_path=socket, decode_responses=True) as redis:
            with patch("core.redis.RedisClient.get_client", AsyncMock(return_value=redis)), \
                    patch.object(capacity, "available_mib", return_value=2048):
                await redis.ping()
                for employee in ("same", str(uuid4())):
                    scope = {}
                    barrier.wait(timeout=30)
                    try:
                        await capacity.acquire(scope, employee)
                    except InferenceError as exc:
                        sender.send(exc.code)
                    else:
                        sender.send("ok")
                    # No contender releases until all acquire calls have returned.
                    barrier.wait(timeout=30)
                    await capacity.release(scope)

    asyncio.run(run())


async def test_limits_across_processes(isolated):
    socket = isolated.connection_pool.connection_kwargs["path"]
    ctx = get_context("spawn")
    barrier = ctx.Barrier(3)
    children = []
    try:
        for _ in range(3):
            reader, writer = ctx.Pipe(duplex=False)
            child = ctx.Process(target=_worker, args=(socket, barrier, writer))
            child.start()
            writer.close()
            children.append((child, reader))
        for child, _ in children:
            await asyncio.to_thread(child.join, 45)
            assert child.exitcode == 0
        for expected in (1, 2):
            results = [reader.recv() for _, reader in children]
            assert sorted(results) == ["media_capacity"] * (3 - expected) + ["ok"] * expected
    finally:
        for child, reader in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
            reader.close()
    await _can_reenter()


@pytest.mark.parametrize("size,free,status", [(512 << 10, 511, 503), (512 << 10, 512, 200),
                                               (4 * MIB, 512, 200), (4 * MIB + 1, 1536, 200)])
async def test_memory_boundary_route(client, system, monkeypatch, size, free, status):
    monkeypatch.setattr(capacity, "available_mib", lambda: free)
    response = await _post(client, _body(size))
    if status == 503:
        _error(response, status, "media_capacity")
        assert not system.posted
        system.ledger.reserve.assert_not_called()
    else:
        assert response.status_code == status and len(system.posted) == 1


@pytest.mark.parametrize("nested", [True, False])
async def test_large_tool_schema_structure_limits(client, system, nested):
    values = 65 * "[" + "0" + 65 * "]" if nested else "[" + "0," * 100001 + "0]"
    schema = json.dumps(dict(chat.QUESTION, tools=chat.TOOLS)).replace(
        '"type": "object"', '"enum": ' + values)
    _error(await _post(client, schema.encode().ljust(5 * MIB)), 400, "invalid_request")
    assert not system.posted
    system.ledger.reserve.assert_not_called()
    await _can_reenter()


async def test_quoted_punctuation_does_not_count_as_structure(client, system):
    message = '{"result": "[[]]"}' * 8000
    raw = json.dumps(dict(model="xl-chat", messages=[
        dict(role="user", content=message),
    ])).encode().ljust(5 * MIB)
    response = await _post(client, raw)
    assert response.status_code == 200
    assert system.posted[0]["messages"][-1]["content"] == message
    await _can_reenter()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_lost_admission_reply_does_not_strand_lease(isolated, memory, monkeypatch, cancelled):
    # Redis really acquired the slot. Lose only its first acknowledgement.
    completed = asyncio.Event()
    original = isolated.eval

    async def lost_reply(*args, **kwargs):
        result = await original(*args, **kwargs)
        if completed.is_set():
            return result
        assert result == 1
        completed.set()
        if cancelled:
            await asyncio.Event().wait()
        raise TimeoutError()

    scope = {}
    with monkeypatch.context() as fault:
        fault.setattr(isolated, "eval", lost_reply)
        first = asyncio.create_task(capacity.acquire(scope, "employee"))
        try:
            await asyncio.wait_for(completed.wait(), 3)
            if cancelled:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                with pytest.raises(InferenceError) as error:
                    await first
                assert (error.value.status, error.value.code) == (503, "media_capacity")
        finally:
            await capacity.release(scope)
    await _can_reenter()
