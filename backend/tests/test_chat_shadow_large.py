"""Exercise the chat-only staging deadline with synthetic bytes and virtual elapsed time."""
import asyncio
from hashlib import sha256

import httpx
import pytest

from services.adapters.kie import chat_shadow
from services.kie_image_fallback_request import replay_request
from tests.test_chat_shadow import A, B, sim as sim, submit, wait


async def stage(sim, monkeypatch, bodies, delays, *, download_seconds=0, lose_lease=False):
    """Run actual scheduling, lease renewal, timeout cancellation and cache publication."""
    loop = asyncio.get_running_loop()
    now = loop.time()
    starts, cancelled, finished = [], [], []
    urls = tuple(bodies)
    hashes = [sha256(bodies[url]).hexdigest() for url in urls]

    async def download(_, url):
        await asyncio.sleep(download_seconds)
        return bodies[url], "image/png"

    async def upload(_, content, mime, filename):
        url = next(u for u in urls if bodies[u] == content)
        attempt = starts.count(url)
        starts.append(url)
        duration, transient = delays[url][attempt]
        started = loop.time()
        try:
            await asyncio.sleep(duration)
        except asyncio.CancelledError:
            cancelled.append(loop.time() - started)
            raise
        if transient:
            if lose_lease:
                sim.redis["lock:" + chat_shadow._key("sample")] = "new-owner"
            raise httpx.ReadTimeout("synthetic")
        finished.append(url)
        return url.replace("cdn.", "staged.")

    monkeypatch.setattr(sim.client, "_download_shadow_image", download)
    monkeypatch.setattr(sim.client, "upload_image_bytes", upload)
    with monkeypatch.context() as clock:
        clock.setattr(loop, "time", lambda: now)
        submit(sim, urls, hashes)
        job = asyncio.create_task(wait(sim))
        # Each tick yields to timers and to cancellation handlers without wall-clock sleeps.
        for _ in range(125 * 16):
            if job.done():
                break
            now += 1 / 16
            await asyncio.sleep(0)
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            pytest.fail("staging exceeded the shared 120 second budget and cleanup allowance")
        record = job.result()
    return record, starts, cancelled, finished


@pytest.mark.parametrize("size,seconds", [(500_000, 65), (2_500_000, 90), (500_000, 99)])
async def test_large_transfer_uses_one_attempt(sim, monkeypatch, size, seconds):
    record, starts, cancelled, _ = await stage(
        sim, monkeypatch, {A: b"a" * size}, {A: [(seconds, False)]})
    assert record["status"] == "ready"
    assert starts == [A] and cancelled == []
    timeout = sim.options[1]["timeout"]
    assert timeout.read >= 100 and timeout.write >= 100


@pytest.mark.parametrize("size,cutoff", [(499_999, 52), (500_000, 100)])
async def test_size_boundary_and_one_retry(sim, monkeypatch, size, cutoff):
    record, starts, cancelled, _ = await stage(
        sim, monkeypatch, {A: b"a" * size}, {A: [(105, False), (2, False)]})
    assert cancelled == pytest.approx([cutoff], abs=.25)
    assert starts == [A, A] and record["status"] == "ready"


async def test_no_retry_with_less_than_twelve_seconds_left(sim, monkeypatch):
    record, starts, _, _ = await stage(
        sim, monkeypatch, {A: b"a" * 500_000}, {A: [(86, True), (1, False)]},
        download_seconds=20)
    assert starts == [A]
    assert record["status"] == "failed" and "staged_urls" not in record


async def test_lost_lease_prevents_retry_before_heartbeat(sim, monkeypatch):
    record, starts, _, _ = await stage(
        sim, monkeypatch, {A: b"a" * 500_000}, {A: [(1, True), (1, False)]}, lose_lease=True)
    assert starts == [A] and record["status"] == "pending"
    assert sim.redis["lock:" + chat_shadow._key("sample")] == "new-owner"


async def test_timeout_after_download_preserves_cache_reserve(sim, monkeypatch):
    record, starts, cancelled, _ = await stage(
        sim, monkeypatch, {A: b"a" * 500_000}, {A: [(97, False)]}, download_seconds=30)
    assert starts == [A] and record["status"] == "failed"
    assert cancelled == pytest.approx([86], abs=1)
    assert "staged_urls" not in record


async def test_mixed_files_complete_out_of_order_and_replay_in_order(sim, monkeypatch):
    record, starts, _, finished = await stage(
        sim, monkeypatch, {A: b"a" * 2_500_000, B: b"b" * 499_999},
        {A: [(90, False)], B: [(1, False)]})
    assert sorted(starts) == [A, B] and finished == [B, A]
    assert record["status"] == "ready"
    replay = replay_request({"model_id": record["request"]["model"]}, record, None)
    assert replay.input["input_urls"] == [url.replace("cdn.", "staged.") for url in (A, B)]
