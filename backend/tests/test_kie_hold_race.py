"""Race original settlement and timeout under independent database transactions."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from tests.test_desktop_ledger import pool, subject, kie_order, balance, ROUTE


def test_expiry_serializes_with_settlement(pool, subject):
    ledger, who = subject
    order = kie_order(ledger, who, maximum=13)
    ledger.uncertain(order)
    assert not ledger.expire_kie_hold(order)
    with ledger._cursor(order) as cur:
        cur.execute("UPDATE desktop_inference SET created_at=now()-interval '61 minutes' WHERE id=%s",
                    (order.request_id,))
    gate = Barrier(3, timeout=10)

    def settle(index):
        gate.wait()
        if index:
            return ledger.expire_kie_hold(order)
        return ledger.finish(order, Decimal('2'), {'total_tokens': 100})

    with ThreadPoolExecutor(3) as executor:
        assert sum(executor.map(settle, range(3))) == 1
    receipt = ledger.lookup(who, ROUTE, order.request_id.replace('-', '') * 2)
    assert (receipt['phase'], receipt['actual']) in {('refunded', 0), ('confirmed', 2)}
    assert not ledger.finish(order, Decimal('2'), {})
    assert not ledger.expire_kie_hold(order)
    assert balance(pool, who) == 100 - receipt['actual']
