"""Concurrent website merges must leave confirmed desktop charges with their owner."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from services.wecom_account_merge import MergeBlocked, merge_users
from tests import test_desktop_ledger, test_desktop_merge

pool = test_desktop_merge.pool
subject = test_desktop_merge.subject
db = test_desktop_merge.db


@pytest.mark.parametrize('charged', [True, False])
def test_two_concurrent_merges_do_not_duplicate_or_move_charges(db, pool, subject, charged):
    ledger, actor = subject
    keep, old, external = str(uuid4()), actor.user_id, str(uuid4())
    if charged:
        test_desktop_ledger.reserve(ledger, actor)
        ledger.dispatch(actor)
        assert ledger.finish(actor, 3, {'total_tokens': 11})
    with pool.connection() as c:
        c.execute('INSERT INTO users(id,credits) VALUES (%s,7)', (keep,))
        c.execute("INSERT INTO wecom_user_mappings(user_id,corp_id,wecom_userid) VALUES (%s,'corp',%s)",
                  (old, external))
    gate = Barrier(2, timeout=5)

    def merge(_):
        gate.wait()
        try:
            asyncio.run(merge_users(db, keep, old, external, 'corp', 'test'))
        except MergeBlocked:
            return False
        return True

    with ThreadPoolExecutor(2) as executor:
        assert sum(executor.map(merge, [0, 1])) == int(not charged)
    with pool.connection() as c:
        rows = c.execute('SELECT id::text,credits FROM users WHERE id IN (%s,%s)', (old, keep)).fetchall()
        assert dict(rows) == ({keep: 7, old: 97} if charged else {keep: 107})
        assert c.execute('SELECT user_id::text FROM wecom_user_mappings WHERE wecom_userid=%s',
                         (external,)).fetchall() == [(old if charged else keep,)]
        if charged:
            assert c.execute('SELECT user_id::text,amount,status FROM credit_transactions WHERE task_id=%s',
                             (actor.request_id,)).fetchall() == [(old, 3, 'confirmed')]
            assert c.execute('SELECT user_id::text,change_amount FROM credits_history WHERE user_id IN (%s,%s)',
                             (old, keep)).fetchall() == [(old, -3)]
