"""Transaction-level recovery probes on the socket-only chat image fixture."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from core.local_db import LocalDBClient
from services.handlers.chat_fetch_ledger import transition
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from services.handlers.chat_image_request import freeze_image_request, LIFECYCLE_KEY
from tests.test_chat_image_lifecycle_postgres import (
    accept, claim, facts, isolated_db, publish, worker_rpc,
)

FETCH = dict(status='failed', fail_code='400', error='Image fetch failed.')
SUCCESS = dict(status='success', image_urls=['https://example.invalid/test.png'])


@pytest.fixture
async def order(facts):
    snapshot = freeze_image_request(dict(mode='image_to_image', prompt='same reference'),
        [dict(workspace_path='sample.png', content_sha256='a'*64, role='reference')],
        origin=facts['snapshot']['origin'], max_requests=2, max_credits=100)
    child = accept(facts, snapshot)['task_id']
    assert claim(facts, child)['outcome'] == 'claimed'
    client = LocalDBClient(psycopg.conninfo.make_conninfo(facts['dsn'], user='everydayai'), min_size=1, max_size=5)
    try:
        svc = ChatImageLifecycle(client, SimpleNamespace())
        raw = await svc.refresh(dict(id=child, user_id=facts['user']))
        token = raw['request_params'][LIFECYCLE_KEY]['claim_token']
        assert worker_rpc(facts, 'mark_chat_image_dispatch', child, token)['outcome'] == 'dispatch'
        assert worker_rpc(facts, 'bind_chat_image_submission', child, token, str(uuid4()))['outcome'] == 'accepted'
        yield svc, await svc.refresh(raw)
    finally:
        client.close()


async def wait(svc, task):
    assert await transition(svc, task, 'wait', payload=FETCH, window=120) == 'waiting'
    return await svc.refresh(task)


async def test_exactly_one_commit_and_no_stale_result(order, facts):
    svc, original = order
    ready = await wait(svc, original)
    outs = await asyncio.gather(*(transition(svc, ready, 'send') for _ in range(10)))
    assert outs.count('sending') == 1 and outs.count('ignored') == 9
    assert await transition(svc, ready, 'result', payload=SUCCESS) == 'ignored'
    assert await transition(svc, ready, 'bind', new_id=original['external_task_id']) == 'ignored'
    assert await transition(svc, ready, 'bind', new_id=original['id']) == 'ignored'
    replacement = str(uuid4())
    assert await transition(svc, ready, 'bind', new_id=replacement) == 'submitted'
    assert await transition(svc, original, 'timeout', seconds=300) == 'ignored'
    assert await transition(svc, original, 'result', payload=SUCCESS) == 'ignored'
    current = await svc.refresh(original)
    assert current['external_task_id'] == replacement
    assert await transition(svc, current, 'wait', payload=FETCH, window=120) == 'ignored'
    assert await transition(svc, current, 'result', payload=SUCCESS) == 'settling'
    publish(facts, original['id'], status='completed')
    with psycopg.connect(facts['dsn']) as db:
        assert db.execute('SELECT status,id::text FROM credit_transactions WHERE task_id=%s',
                          (original['id'],)).fetchall() == [('confirmed', original['credit_transaction_id'])]


@pytest.mark.parametrize('action', ['unknown', 'reject', 'fail', 'late_success', 'revoked', 'stale'])
async def test_unfinished_or_invalid_dispatch(order, facts, action):
    svc, original = order
    ready = await wait(svc, original)
    assert await transition(svc, ready, 'timeout', seconds=300) == 'ignored'
    if action == 'late_success':
        assert await transition(svc, original, 'result', payload=SUCCESS) == 'settling'
    elif action == 'revoked':
        with psycopg.connect(facts['dsn']) as db:
            db.execute("UPDATE users SET status='disabled' WHERE id=%s", (facts['user'],))
        assert await transition(svc, ready, 'send') == 'settling'
    elif action == 'stale':
        bad = deepcopy(ready)
        bad['request_params'][LIFECYCLE_KEY]['claim_token'] = str(uuid4())
        assert await transition(svc, bad, 'send') == 'ignored'
        assert await transition(svc, bad, 'result', payload=SUCCESS) == 'ignored'
        assert await transition(svc, original, 'send') == 'ignored'
        return
    elif action == 'fail':
        assert await transition(svc, ready, 'fail') == 'settling'
    else:
        assert await transition(svc, ready, 'send') == 'sending'
        assert await transition(svc, ready, 'timeout', seconds=300) == 'ignored'
        if action == 'unknown':
            assert await transition(svc, ready, 'unknown', seconds=300) == 'uncertain'
            assert await transition(svc, ready, 'result', payload=FETCH) == 'ignored'
        else:
            assert await transition(svc, ready, 'reject') == 'settling'
    assert await transition(svc, ready, 'send') == 'ignored'
    if action not in ('late_success', 'unknown'):
        publish(facts, original['id'])
        with psycopg.connect(facts['dsn']) as db:
            assert db.execute("SELECT status FROM credit_transactions WHERE task_id=%s",
                              (original['id'],)).fetchall() == [('refunded',)]


@pytest.mark.parametrize('payload', [
    {**FETCH, 'fail_code': '500'}, {**FETCH, 'error': 'Invalid image format'},
    {**FETCH, 'error': 'Image fetch failed. Policy denied.'}, SUCCESS,
])
async def test_other_failures_never_arm_retry(order, payload):
    svc, original = order
    assert await transition(svc, original, 'wait', payload=payload, window=120) == 'settling'
    current = await svc.refresh(original)
    assert 'chat_fetch' not in current['request_params'][LIFECYCLE_KEY]
    assert current['result'] == payload


@pytest.mark.parametrize('seconds', [125, 1000])
async def test_poll_after_upload_deadline(order, facts, seconds):
    svc, original = order
    with psycopg.connect(facts['dsn']) as db:
        db.execute("""UPDATE tasks SET request_params=jsonb_set(request_params,
                   '{_media_lifecycle_v1,accepted_at}', to_jsonb(now()-make_interval(secs=>%s)))
                   WHERE id=%s""", (seconds, original['id']))
    task = await svc.refresh(original)
    if seconds == 1000:
        assert await transition(svc, task, 'wait', payload=FETCH, window=120) == 'settling'
    else:
        ready = await wait(svc, task)
        fetch = ready['request_params'][LIFECYCLE_KEY]['chat_fetch']
        assert fetch['dispatch_deadline'] > fetch['deadline']
        assert await transition(svc, ready, 'send') == 'sending'


async def test_cross_task_external_id_denied(order, facts):
    svc, original = order
    other = str(uuid4())
    with psycopg.connect(facts['dsn']) as db:
        db.execute("UPDATE tasks SET external_task_id=%s WHERE id=%s", (other, facts['parent']))
    ready = await wait(svc, original)
    assert await transition(svc, ready, 'send') == 'sending'
    assert await transition(svc, ready, 'bind', new_id=other) == 'ignored'
    assert await transition(svc, ready, 'unknown', seconds=300) == 'uncertain'
    assert (await svc.refresh(original))['external_task_id'] == original['external_task_id']


async def test_lost_hold_does_not_authorize_order(order, facts):
    svc, original = order
    ready = await wait(svc, original)
    with psycopg.connect(facts['dsn']) as db:
        db.execute("UPDATE credit_transactions SET status='refunded' WHERE task_id=%s", (original['id'],))
    assert await transition(svc, ready, 'send') == 'settling'
    assert await transition(svc, ready, 'send') == 'ignored'


async def test_original_failure_recorded_if_not_personal(order, facts):
    svc, original = order
    # Simulate an earlier non-chat destination on an otherwise valid order.
    from services.handlers.chat_image_request import REQUEST_KEY, canonical_hash
    from psycopg.types.json import Jsonb
    snapshot = deepcopy(original['request_params'][REQUEST_KEY])
    snapshot['origin']['destination'] = 'detail_project'
    snapshot.pop('request_hash')
    snapshot['request_hash'] = canonical_hash(snapshot)
    with psycopg.connect(facts['dsn']) as db:
        db.execute("UPDATE tasks SET request_params=jsonb_set(request_params,'{_media_request_v1}',%s) WHERE id=%s",
                   (Jsonb(snapshot), original['id']))
    task = await svc.refresh(original)
    assert await transition(svc, task, 'wait', payload=FETCH, window=120) == 'settling'
    assert (await svc.refresh(task))['result'] == FETCH


@pytest.mark.parametrize('blocker', ['none', 'membership', 'organization'])
async def test_membership_at_send(facts, blocker):
    org = facts['org'] = str(uuid4())
    with psycopg.connect(facts['dsn']) as db:
        db.execute('INSERT INTO organizations(id) VALUES (%s)', (org,))
        db.execute('INSERT INTO org_members(org_id,user_id) VALUES (%s,%s)', (org, facts['user']))
        db.execute('UPDATE conversations SET org_id=%s WHERE user_id=%s', (org, facts['user']))
        db.execute('UPDATE tasks SET org_id=%s WHERE id=%s', (org, facts['parent']))
    origin = {**facts['snapshot']['origin'], 'org_id': org}
    snap = freeze_image_request(dict(mode='image_to_image', prompt='original'),
        [dict(workspace_path='sample.png', content_sha256='d'*64, role='reference')],
        origin=origin, max_requests=2, max_credits=100)
    from tests.test_chat_image_lifecycle_postgres import connection
    from psycopg.types.json import Jsonb
    with connection(facts) as c:
        receipt = c.execute('SELECT accept_chat_image_request(%s,%s,%s,%s)',
                            (facts['parent'], facts['token'], Jsonb(snap), org)).fetchone()[0]
    child = receipt['task_id']
    token = str(uuid4())
    worker_rpc(facts, 'claim_chat_image_submission', child, token, 60, org)
    worker_rpc(facts, 'mark_chat_image_dispatch', child, token, org)
    worker_rpc(facts, 'bind_chat_image_submission', child, token, str(uuid4()), org)
    client = LocalDBClient(psycopg.conninfo.make_conninfo(facts['dsn'], user='everydayai'), min_size=1, max_size=3)
    try:
        svc = ChatImageLifecycle(client, SimpleNamespace())
        original = await svc.refresh(dict(id=child, user_id=facts['user'], org_id=org))
        ready = await wait(svc, original)
        with psycopg.connect(facts['dsn']) as db:
            if blocker == 'membership':
                db.execute("UPDATE org_members SET status='disabled' WHERE org_id=%s", (org,))
            if blocker == 'organization':
                db.execute("UPDATE organizations SET status='disabled' WHERE id=%s", (org,))
        assert await transition(svc, ready, 'send') == ('sending' if blocker == 'none' else 'settling')
    finally:
        client.close()


async def test_restage_once_preserves_deadline_and_fences_stale_waiters(order):
    svc, original = order
    ready = await wait(svc, original)
    outs = await asyncio.gather(*(transition(svc, ready, 'restage') for _ in range(8)))
    assert outs.count('restaging') == 1 and outs.count('ignored') == 7
    refreshed = await svc.refresh(original)
    fetch = refreshed['request_params'][LIFECYCLE_KEY]['chat_fetch']
    assert fetch['deadline'] == ready['request_params'][LIFECYCLE_KEY]['chat_fetch']['deadline']
    assert fetch['restaged'] is True and fetch['deadline'] - fetch['restaged_at'] >= 12
    assert fetch['phase'] == 'waiting'
    assert refreshed['version'] == ready['version'] + 1
    assert await transition(svc, ready, 'fail') == 'ignored'
    assert await transition(svc, ready, 'send') == 'ignored'
    assert await transition(svc, refreshed, 'restage') == 'ignored'
    assert await transition(svc, refreshed, 'send') == 'sending'


async def test_restage_insufficient_time_keeps_original_wait(order):
    svc, original = order
    assert await transition(svc, original, 'wait', payload=FETCH, window=10) == 'waiting'
    ready = await svc.refresh(original)
    assert await transition(svc, ready, 'restage') == 'ignored'
    assert await transition(svc, ready, 'fail') == 'settling'


@pytest.mark.parametrize('action', ['restage', 'send'])
async def test_new_price_does_not_authorize_io(order, monkeypatch, action):
    svc, original = order
    ready = await wait(svc, original)
    monkeypatch.setattr('services.handlers.chat_image_request.calculate_image_cost',
                        lambda **kwargs: dict(user_credits=999, kie_cost=999))
    assert await transition(svc, ready, action) == 'settling'
    assert (await svc.refresh(original))['result'] == FETCH
