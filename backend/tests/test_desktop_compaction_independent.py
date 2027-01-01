"""Independent rolling-prefix tests. Synthetic receipts, real local Redis, in-memory HTTP."""
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.desktop_kie_cache import plan_cache
from services.desktop_kie_messages import build_payload
from services.desktop_kie_provider import stream_kie
from tests.test_desktop_kie_provider import (
    CALL, CLAUDE_REPLY, HAIKU, SONNET, TOOL, wire,  # noqa: F401
)
from tests.test_xl_cache_policy import isolated  # noqa: F401

# Independent supplier-side cost fixtures, in microcredits per token.
RATES = {HAIKU: (12, 15, 1, 60), SONNET: (160, 200, 8, 800)}
ACTOR = SimpleNamespace(org_id="tenant-test", user_id="employee-test")
BRANCH = "personal_compaction_fixture"


def _history():
    return dict(
        messages=[
            dict(role="system", content="Keep private order evidence intact. " * 280),
            dict(role="user", content="Track the shipment."),
        ],
        max_tokens=128,
        tools=[TOOL],
    )


def _append(args, turn):
    call = dict(CALL, id=f"order_{turn}")
    args["messages"].extend([
        dict(role="assistant", tool_calls=[call]),
        dict(role="tool", tool_call_id=call["id"], content=f"Parcel {turn} confirmed. " * 16),
    ])


def _compress(args, turn, *, to_system=False):
    # Emulate a client summary. The newest tool/result pair must stay linked.
    messages = args["messages"]
    summary = dict(role="system" if to_system else "user", content=f"Private summary {turn}.")
    messages[:] = [messages[0], summary, messages[1], *messages[-2:]] if to_system else [
        messages[0], summary, *messages[-2:],
    ]


async def _turn(wire, args, model, *, mark, read=0, write=0, charge=None):
    order = str(uuid4())
    expected = build_payload(model, args)
    info = {}
    plan = await plan_cache(model, args, ACTOR, BRANCH, order, diagnostic=info, validated_wire=expected)
    assert bool(plan) == mark, info

    # Vary input as tool rounds accumulate. No top-level total double counting.
    total = 6100 + len(args["messages"]) * 64
    ordinary = total - read - write
    p, w, r, o = RATES[model]
    if charge is None:
        charge = Decimal(ordinary * p + write * w + read * r + 4 * o) / 1_000_000
    usage = dict(input_tokens=ordinary, output_tokens=4,
                 cache_read_input_tokens=read, cache_creation_input_tokens=write)
    calls = wire(dict(CLAUDE_REPLY, usage=usage, credits_consumed=str(charge)))
    chunks = [c async for c in stream_kie(model, "mock", dict(
        args, _kie_cache=plan, _kie_order=order, _kie_decision=info,
    ))]
    assert [c.credits_consumed for c in chunks if c.credits_consumed is not None] == [charge]
    assert chunks[-1].prompt_tokens == total
    [(_, payload)] = calls
    calls.clear()  # Assert a single submission per turn without retaining old histories.
    blocks = [*payload["system"], *(b for m in payload["messages"] for b in m["content"])]
    markers = [b.pop("cache_control") for b in blocks if "cache_control" in b]
    assert markers == ([{"type": "ephemeral"}] if mark else [])
    assert payload == expected == build_payload(model, args)
    return plan, info


@pytest.mark.parametrize("model", [HAIKU, SONNET])
@pytest.mark.parametrize("turns", [100, 200])
async def test_repeated_history_compaction(isolated, wire, model, turns):
    args = _history()
    for turn in range(turns):
        age = turn % 40
        if turn and not age:
            _compress(args, turn, to_system=(turn % 80 == 0))
        plan, info = await _turn(
            wire, args, model, mark=age >= 2,
            read=5200 if age > 2 else 0,
            write=5200 if age == 2 else 128 if age > 2 else 0,
        )
        assert plan is not None and plan.ticket.feedback == "continue", info
        if turn and not age:
            assert info["change"] == "changed"
        if age >= 2:
            assert info["change"] == "append"
            assert plan.ticket.target.kind == "tool_result"
        _append(args, turn)
    state = await isolated.hgetall(plan.ticket.key)
    assert "pause" not in state and "owner" not in state
    assert 0 < await isolated.ttl(plan.ticket.key) <= 300
    assert not any(s in str(state) for s in ("Private summary", "Parcel", ACTOR.user_id, BRANCH))


async def _paid_history(wire, model, *, recovered):
    args = _history()
    for turn in range(4 if recovered else 3):
        await _turn(wire, args, model, mark=turn >= 2,
                    read=5200 if turn == 3 else 0, write=5200 if turn == 2 else 0)
        _append(args, turn)
    return args


@pytest.mark.parametrize("model", [HAIKU, SONNET])
async def test_rapid_rewrites_need_four_stable_observations(isolated, wire, model):
    args = await _paid_history(wire, model, recovered=True)
    _compress(args, 4)
    await _turn(wire, args, model, mark=False)
    _append(args, 4)
    _compress(args, 5, to_system=True)
    for turn in range(4):
        await _turn(wire, args, model, mark=False)
        _append(args, turn + 5)
    await _turn(wire, args, model, mark=True, write=5200)
    _append(args, 9)
    await _turn(wire, args, model, mark=True, read=5200)


@pytest.mark.parametrize("model", [HAIKU, SONNET])
@pytest.mark.parametrize("condition", ["unpaid", "implicit", "excess_cost"])
async def test_rewrite_never_bypasses_suspension(isolated, wire, model, condition):
    args = await _paid_history(wire, model, recovered=condition != "unpaid")
    _compress(args, 4)
    plan, _ = await _turn(wire, args, model, mark=False, read=3200 if condition == "implicit" else 0)
    if condition == "excess_cost":
        _append(args, 4)
        await _turn(wire, args, model, mark=False)
        _append(args, 5)
        plan, _ = await _turn(wire, args, model, mark=True, write=5200, charge=Decimal("2.70"))
    assert await isolated.hexists(plan.ticket.key, "pause")
    assert 3500 < await isolated.ttl(plan.ticket.key) <= 3600
    _append(args, 6)
    denied, info = await _turn(wire, args, model, mark=False)
    assert denied is None and info["reason"] == "temporarily_suspended"


@pytest.mark.parametrize("model", [HAIKU, SONNET])
async def test_previous_savings_cannot_subsidize_another_write(isolated, wire, model):
    args = await _paid_history(wire, model, recovered=True)
    _compress(args, 4, to_system=True)
    for turn in (4, 5):
        await _turn(wire, args, model, mark=False)
        _append(args, turn)
    await _turn(wire, args, model, mark=True, write=5200)
    _append(args, 6)
    # A real hit but just 0.001 credit cheaper than ordinary input. This does
    # not cover the new write even though savings from the earlier run would.
    price, _, _, output = RATES[model]
    total = 6100 + len(args["messages"]) * 64
    cost = Decimal(price * total + output * 4 - 1000) / 1_000_000
    plan, _ = await _turn(wire, args, model, mark=True, read=5200, charge=cost)
    assert plan.ticket.feedback == "negative_savings"
    _compress(args, 7)
    denied, info = await _turn(wire, args, model, mark=False)
    assert denied is None and info["reason"] == "temporarily_suspended"
