"""Synthetic Bailian usage, isolated ledger and no external requests."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from services.desktop_bailian_rates import POINT_UNITS, cost_units, reserve_points
from services.desktop_chat import bailian_credits
from services.desktop_ledger import DesktopLedger
from tests.test_desktop_ledger import balance, kie_order, pool, subject  # noqa: F401

FAST = 'qwen4-35b-a3b'


@pytest.mark.parametrize('model, ordinary, read, output', [
    (FAST, 400, 20, 2400),
    ('qwen4-max', 10000, 500, 30000),
    ('deepseek-v4-pro', 12000, 1000, 24000),
    ('kimi-k2.5', 4000, 800, 21000),
])
def test_read_discount_and_missing_receipt(model, ordinary, read, output):
    usage = dict(prompt_tokens=20000, completion_tokens=1000, reasoning_tokens=900)
    assert cost_units(model, usage) == 1000 * output
    miss = cost_units(model, dict(usage, cached_tokens=0))
    hit = cost_units(model, dict(usage, cached_tokens=19000))
    assert miss == 20000 * ordinary + 1000 * output
    assert hit == 1000 * ordinary + 19000 * read + 1000 * output
    assert hit < miss <= reserve_points(model, 20000, 1000) * POINT_UNITS
    assert cost_units(model, dict(usage, cached_tokens=20001)) is None


def test_cache_writes_and_aggregate_cost():
    mixed = dict(prompt_tokens=4771, completion_tokens=4, cached_tokens=4746,
                 cache_creation_input_tokens=17)
    assert cost_units(FAST, mixed) == 8 * 400 + 4746 * 20 + 17 * 500 + 4 * 2400
    assert cost_units(FAST, dict(mixed, cache_creation_input_tokens=26)) is None
    # Aggregates are for reconciliation only, never replay an original order.
    observed = dict(prompt_tokens=182168918, cached_tokens=181515776, completion_tokens=37031)
    assert cost_units(FAST, observed) == 3980446720
    assert bailian_credits(FAST, observed) == Decimal('113.727049')


def test_shared_chat_carry_under_concurrency_and_duplicate_receipts(pool, subject):
    ledger, employee = subject
    usage = dict(prompt_tokens=175000, cached_tokens=175000, completion_tokens=0)
    orders = [kie_order(ledger, employee, FAST) for _ in range(19)]
    with ThreadPoolExecutor(6) as workers:
        assert sum(workers.map(lambda a: ledger.finish(a, Decimal('0.1'), usage), orders * 2)) == 19
    assert balance(pool, employee) == 99
    with ledger._cursor(employee) as cur:
        cur.execute("""SELECT price_version, usage FROM desktop_inference
                       WHERE user_id=%s AND org_id=%s""", (employee.user_id, employee.org_id))
        rows = cur.fetchall()
        assert len(rows) == 19
        for row in rows:
            assert row['price_version'] == 'xl-bailian-cache-v1'
            assert row['usage']['bailian_cost_nano_cny'] == 3500000
            assert row['usage']['bailian_cost_micros'] == 100000
            assert 'kie_cost_micros' not in row['usage']
    restored = DesktopLedger(pool, price_version='test')
    failed = kie_order(restored, employee, FAST)
    assert restored.failed(failed)
    assert not restored.finish(failed, Decimal('0.1'), usage)
    last = kie_order(restored, employee)
    assert restored.finish(last, Decimal('0.1'), {})
    assert restored.status(employee, last.request_id)['usage']['kie_carry_micros'] == 0
    assert balance(pool, employee) == 98


def test_bailian_receipt_mismatch_rolls_back_without_carry(pool, subject):
    ledger, employee = subject
    order = kie_order(ledger, employee, FAST, maximum=1)
    usage = dict(prompt_tokens=100000, cached_tokens=0, completion_tokens=0)
    with pytest.raises(ValueError):
        ledger.finish(order, Decimal('0.5'), usage)
    with pytest.raises(ValueError):
        ledger.finish(order, bailian_credits(FAST, usage), usage)
    assert ledger.status(employee, order.request_id)['actual'] is None
    assert ledger.failed(order)
    assert balance(pool, employee) == 100
    after = kie_order(ledger, employee)
    ledger.finish(after, Decimal('0.9'), {})
    assert balance(pool, employee) == 100


def test_unpriced_write_excludes_unknown_part_without_freezing(subject, pool):
    ledger, actor = subject
    model = 'deepseek-v4-pro'
    order = kie_order(ledger, actor, model, maximum=10)
    usage = dict(prompt_tokens=5000, completion_tokens=1000, cached_tokens=2000,
                 cache_creation_input_tokens=1000)
    assert cost_units(model, usage) == 50_000_000
    assert ledger.finish(order, bailian_credits(model, usage), usage)
    receipt = ledger.status(actor, order.request_id)
    assert receipt['actual'] == 1 and receipt['phase'] == 'confirmed'
    assert 'bailian_cost_nano_cny' not in receipt['usage']
    assert balance(pool, actor) == 99
