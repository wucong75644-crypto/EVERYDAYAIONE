"""Disposable socket-only PostgreSQL. Synthetic token distribution, no order replay."""
from decimal import Decimal
from uuid import uuid4

from services.desktop_chat import bailian_credits
from services.desktop_inference import Principal
from services.desktop_ledger import DesktopLedger
from tests.test_desktop_ledger import ROUTE, balance, kie_order, pool, subject  # noqa: F401


def test_synthetic_cached_batch_and_mixed_wallet_restart(pool, subject):
    ledger, actor = subject
    with pool.connection() as db:
        db.execute("UPDATE users SET credits=800 WHERE id=%s", (actor.user_id,))

    def count(total, i):
        # Distribute aggregate counts evenly. This is not the real per-call breakdown.
        return total // 772 + int(i < total % 772)

    model = "qwen4-35b-a3b"
    micro_total = 0
    for i in range(772):
        if i == 312:
            ledger = DesktopLedger(pool, price_version="test")
        prompt, read, out = [count(n, i) for n in (182168918, 181515776, 37031)]
        receipt = dict(prompt_tokens=prompt, completion_tokens=out, cached_tokens=read,
                       total_tokens=prompt + out)
        order = Principal(actor.org_id, actor.user_id, str(uuid4()))
        key = uuid4().hex * 2
        ledger.reserve(order, ROUTE, key, uuid4().hex * 2, "xl-chat", model, 16, None)
        ledger.dispatch(order)
        amount = bailian_credits(model, receipt)
        expected = ((prompt - read) * 400 + read * 20 + out * 2400 + 17) // 35
        assert amount * 1_000_000 == expected
        assert ledger.finish(order, amount, receipt)
        micro_total += expected
        if i % 59 == 0:
            assert not ledger.finish(order, amount, receipt)
            assert not ledger.failed(order)
            assert ledger.lookup(actor, ROUTE, key)["phase"] == "confirmed"
            assert balance(pool, actor) == 800 - micro_total // 1_000_000

    assert abs(Decimal(micro_total) / 1_000_000 - Decimal("3.98044672") / Decimal("0.035")) < Decimal("0.000386")
    assert balance(pool, actor) == 687
    first = kie_order(ledger, actor)
    assert ledger.failed(first)
    assert balance(pool, actor) == 687
    second = kie_order(ledger, actor)
    assert ledger.finish(second, Decimal("0.30"), {"total_tokens": 1000})
    assert balance(pool, actor) == 686
    usage = ledger.status(actor, second.request_id)["usage"]
    assert usage["kie_carry_micros"] == (micro_total + 300000) % 1_000_000
