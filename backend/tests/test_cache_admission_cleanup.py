"""Delay only a completed Redis command's acknowledgement on a private socket."""
import asyncio

import pytest

from services import model_cache_policy as policy
from services.enterprise_cache import approved_scope, reserve_public
from services.prompt_builder.layers.static_layer import StaticLayer
from tests.test_enterprise_cache import MODEL, ORG, PROTOCOL
from tests.test_xl_cache_policy import isolated  # noqa: F401


@pytest.fixture
async def ready(isolated):
    scope = approved_scope(ORG, MODEL, PROTOCOL, StaticLayer.render(), None, None)
    for user in ("employee-a", "employee-b"):
        ticket = await reserve_public(scope, user, "observed-" + user)
        assert not ticket.enabled
        await ticket.finish(10000, {"cached_tokens": 0})
    assert await isolated.hget(ticket.key, "observed") == "2"
    return scope, ticket.key


@pytest.mark.parametrize("mode", ["timeout", "cancel"])
async def test_applied_before_ack(isolated, ready, monkeypatch, mode):
    scope, key = ready
    applied = asyncio.Event()
    original = isolated.eval
    admissions = []

    async def delay(script, *args):
        outcome = await original(script, *args)
        if script == policy._ADMIT:
            admissions.append(outcome)
            applied.set()
            await asyncio.sleep(1)
        return outcome

    with monkeypatch.context() as patch:
        patch.setattr(isolated, "eval", delay)
        task = asyncio.create_task(reserve_public(scope, "employee-c", "third"))
        await asyncio.wait_for(applied.wait(), timeout=2)
        assert await isolated.hexists(key, "owner")
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert not (await task).enabled
    assert admissions == [2]
    state = await isolated.hgetall(key)
    assert "owner" not in state and "pause" not in state
    assert state["observed"] == "2"
    assert 0 < await isolated.ttl(key) <= 300
    replacement = await reserve_public(scope, "employee-d", "fourth")
    assert replacement.enabled
    await replacement.abandon()


@pytest.mark.parametrize("case", ["replacement", "cleanup_unavailable", "cleanup_timeout"])
async def test_lost_ack_cleanup_is_conditional_and_bounded(isolated, ready, monkeypatch, case):
    scope, key = ready
    original = isolated.eval
    attempts = []
    owners = []

    async def fail(script, *args):
        attempts.append(script)
        if script == policy._ADMIT:
            assert await original(script, *args) == 2
            if case == "replacement":
                await isolated.hset(key, "owner", "different-request")
            owners.append(await isolated.hget(key, "owner"))
            raise ConnectionError("synthetic acknowledgement failure")
        if case == "cleanup_unavailable":
            raise ConnectionError("offline")
        if case == "cleanup_timeout":
            await asyncio.sleep(5)
        return await original(script, *args)

    with monkeypatch.context() as patch:
        patch.setattr(isolated, "eval", fail)
        ticket = await asyncio.wait_for(reserve_public(scope, "employee-c", "third"), 2)
    assert not ticket.enabled and ticket.reason == "unavailable"
    assert attempts.count(policy._ADMIT) == 1 and len(attempts) == 2
    assert owners and owners[0] and owners == [await isolated.hget(key, "owner")]
    assert 300 < await isolated.ttl(key) <= 3600
    blocked = await reserve_public(scope, "employee-d", "fourth")
    assert not blocked.enabled and blocked.reason == "concurrent_write"


async def test_post_dispatch_lost_report_retains_lease(isolated, ready, monkeypatch):
    scope, key = ready
    ticket = await reserve_public(scope, "employee-c", "third")
    assert ticket.enabled
    attempts = []

    async def offline(script, *args):
        attempts.append(script)
        raise ConnectionError("feedback unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(isolated, "eval", offline)
        await ticket.finish(10000, {"cached_tokens": 9000, "cache_creation_input_tokens": 0})
        await ticket.abandon()
    assert attempts == [policy._REPORT]
    assert await isolated.hget(key, "owner") == ticket.owner
    assert 300 < await isolated.ttl(key) <= 3600
    blocked = await reserve_public(scope, "employee-d", "fourth")
    assert not blocked.enabled and blocked.reason == "concurrent_write"
