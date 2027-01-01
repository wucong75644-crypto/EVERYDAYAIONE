"""Disposable socket Redis only. No model requests or employee credits."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.test_long_cache import ACTOR, HAIKU, SONNET, enable, receipt, start, task
from tests.test_xl_cache_policy import isolated


async def observe(branch, *, actor=ACTOR, model=SONNET):
    for _ in range(2):
        p, info = await start(task(), actor=actor, model=model, branch=branch)
        assert p is not None and not p and info["reason"] == "insufficient_reuse"
        await p.ticket.report(receipt(), Decimal("1.44"))
        assert p.ticket.feedback == "continue"


A, B, C = "a" * 64, "b" * 64, "c" * 64


async def eligible(branch):
    await observe(branch)
    return await start(task(), branch=branch)


async def cold():
    p, _ = await eligible(A)
    assert p
    await p.ticket.report(receipt(write=8900), Decimal("1.80"))
    return p.ticket


async def test_distinct_branches_atomic_gate(enable, isolated):
    branches = [f"{n:064x}" for n in range(12)]
    await asyncio.gather(*(observe(b) for b in branches))
    offers = await asyncio.gather(*(start(task(), branch=b) for b in branches))
    winner, = [p for p, _ in offers if p]
    for p, info in offers:
        if not p:
            assert p is not None and info["reason"] == "concurrent_write"
            await p.ticket.report(receipt(), Decimal("1.44"))
    budget = winner.ticket.cost_key
    assert await isolated.get(budget) == "busy:" + winner.ticket.owner
    await winner.ticket.abandon()
    assert await isolated.get(budget) is None
    retry = next(b for b, (p, _) in zip(branches, offers) if not p)
    p, _ = await start(task(), branch=retry)
    assert p
    await p.ticket.abandon()


async def test_debt_blocks_rotation_but_not_observation_and_is_repaid(enable, isolated):
    t = await cold()
    assert await isolated.get(t.cost_key) == "debt:" + t.owner
    assert 3500 < await isolated.ttl(t.cost_key) <= 3600
    assert 0 < await isolated.ttl(t.key) <= 300
    p, info = await eligible(B)
    assert not p and info["reason"] == "employee_unrepaid"
    assert p.ticket.target is None
    await p.ticket.report(receipt(), Decimal("1.44"))
    assert await isolated.get(t.cost_key) == "debt:" + t.owner
    follow, _ = await start(task(), branch=A)
    assert follow
    await follow.ticket.report(receipt(read=8500, write=250), Decimal("0.16"))
    assert await isolated.get(t.cost_key) is None
    p, _ = await start(task(), branch=B)
    assert p
    await p.ticket.abandon()


@pytest.mark.parametrize("event", ["history_expiry", "missing", "abandon", "zero", "malformed"])
async def test_loss_cannot_unlock_other_branch(enable, isolated, event):
    t = await cold()
    if event == "history_expiry":
        await isolated.delete(t.key)
    else:
        p, _ = await start(task(), branch=A)
        assert p
        if event == "abandon":
            await p.ticket.abandon()
        elif event == "zero":
            await p.ticket.report(receipt(write=8900), Decimal("1.80"))
        elif event == "malformed":
            await p.ticket.report({}, Decimal("1.80"))
        # missing receipt leaves the busy lease active
    blocked, info = await eligible(B)
    assert not blocked and info["reason"] in {"employee_unrepaid", "concurrent_write"}
    await blocked.ticket.abandon()
    assert 3500 < await isolated.ttl(t.cost_key) <= 3600
    assert len(await isolated.keys("model:kie-cost:v1:*")) == 1


async def test_staff_org_model_isolation(enable, isolated):
    t = await cold()
    for actor, model in [
        (SimpleNamespace(user_id="second", org_id=ACTOR.org_id), SONNET),
        (SimpleNamespace(user_id=ACTOR.user_id, org_id="elsewhere"), SONNET),
        (ACTOR, HAIKU),
    ]:
        await observe(C, actor=actor, model=model)
        p, _ = await start(task(), actor=actor, model=model, branch=C)
        assert p and p.ticket.cost_key != t.cost_key
        await p.ticket.abandon()
    assert await isolated.get(t.cost_key) == "debt:" + t.owner


async def test_expired_owner_cannot_release_new_lease(enable, isolated):
    p, _ = await eligible(A)
    assert p
    await isolated.delete(p.ticket.key, p.ticket.cost_key)
    q, _ = await eligible(B)
    assert q
    await p.ticket.abandon()
    assert await isolated.get(q.ticket.cost_key) == "busy:" + q.ticket.owner
    await q.ticket.abandon()
