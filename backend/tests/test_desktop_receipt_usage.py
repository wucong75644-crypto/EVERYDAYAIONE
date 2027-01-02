"""Isolated PostgreSQL and synthetic ledger usage. No provider I/O."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.desktop_inference import InferenceError, Principal
from services.desktop_receipt_usage import chat_metrics
from tests import test_desktop_ledger as pg, test_desktop_independent as flow

pool = pg.pool
subject = pg.subject
api = flow.api


def _rows(ledger, actor):
    now = datetime.now(timezone.utc)
    return ledger.usage(actor, now - timedelta(minutes=5), now)


def _usage(prompt, **details):
    return dict(prompt_tokens=prompt, completion_tokens=10, total_tokens=prompt + 10, **details)


def test_idempotent_receipts_and_weighted_coverage(subject, pool):
    ledger, actor = subject
    order = pg.kie_order(ledger, actor)
    receipt = _usage(900, cached_tokens=720, cache_creation_input_tokens=20, reasoning_tokens=3)
    with ThreadPoolExecutor(4) as workers:
        assert sum(workers.map(lambda _: ledger.finish(order, Decimal('0.02'), receipt), range(6))) == 1
    expected = dict(_usage(900), prompt_tokens_details=dict(cached_tokens=720, cache_creation_input_tokens=20),
                    completion_tokens_details=dict(reasoning_tokens=3), kie_cost_micros=20000,
                    kie_carry_micros=20000)
    assert ledger.lookup(actor, pg.ROUTE, order.request_id.replace('-', '') * 2)['usage'] == expected
    assert ledger.status(actor, order.request_id)['usage'] == expected
    zero = pg.kie_order(ledger, actor)
    ledger.finish(zero, Decimal('0.01'), _usage(100, cached_tokens=0, reasoning_tokens=0))
    assert ledger.status(actor, zero.request_id)['usage']['prompt_tokens_details'] == {'cached_tokens': 0}
    old = pg.kie_order(ledger, actor)
    ledger.finish(old, Decimal('0.07'), _usage(2000))
    assert 'prompt_tokens_details' not in ledger.status(actor, old.request_id)['usage']
    refund = pg.kie_order(ledger, actor)
    ledger.failed(refund)
    groups = {r['phase']: r for r in _rows(ledger, actor)}
    assert groups['refunded']['cache_coverage'] is None and groups['refunded']['kie_credits'] is None
    row = groups['confirmed']
    assert row['requests'] == 3 and row['credits'] == 0 and pg.balance(pool, actor) == 100
    assert row['kie_cost_micros'] == 100000 and row['kie_credits'] == '0.100000'
    assert row['kie_priced_requests'] == 3 and row['kie_baseline_micros'] == 37800
    assert row['tokens'] == 3030 and row['prompt_tokens'] == 3000 and row['completion_tokens'] == 30
    assert row['cached_tokens'] == 720 and row['cache_creation_input_tokens'] == 20
    assert row['reasoning_tokens'] == 3 and row['cache_reported_requests'] == 2
    assert row['cache_eligible_prompt_tokens'] == 1000 and row['cache_hit_rate'] == 0.72
    assert row['cache_coverage'] == pytest.approx(2/3)


def test_tenant_and_member_boundary_and_legacy_rows(subject, pool):
    ledger, owner = subject
    colleague = Principal(owner.org_id, str(uuid4()), str(uuid4()))
    other = Principal(*(str(uuid4()) for _ in range(3)))
    with pool.connection() as c:
        c.execute('INSERT INTO organizations(id) VALUES(%s)', (other.org_id,))
        for who in (colleague, other):
            c.execute('INSERT INTO users(id,credits) VALUES(%s,100)', (who.user_id,))
            c.execute("INSERT INTO org_members(org_id,user_id,role) VALUES(%s,%s,'member')",
                      (who.org_id, who.user_id))
    for who in (colleague, other):
        ledger.finish(pg.kie_order(ledger, who), Decimal('0.2'), _usage(100, cached_tokens=20))
    pg.reserve(ledger, owner)
    ledger.dispatch(owner)
    ledger.finish(owner, 0, _usage(100))
    own, peer = sorted(_rows(ledger, owner), key=lambda r: str(r['user_id']) != owner.user_id)
    assert str(peer['user_id']) == colleague.user_id and peer['cache_hit_rate'] == 0.2
    assert own['cache_coverage'] == 0 and own['cache_hit_rate'] is None
    assert own['cached_tokens'] is None and own['kie_cost_micros'] is None and own['kie_credits'] is None
    with pytest.raises(InferenceError) as error:
        _rows(ledger, colleague)
    assert error.value.status == 403
    for who in (colleague, other):
        with pytest.raises(InferenceError) as error:
            ledger.status(who, owner.request_id)
        assert error.value.status == 404
        with pytest.raises(InferenceError) as error:
            ledger.lookup(who, pg.ROUTE, 'a'*64)
        assert error.value.status == 404


def test_untrusted_optional_fields_do_not_change_original_cost_or_totals():
    completion = SimpleNamespace(usage=_usage(20), usage_details={
        'prompt_tokens_details': {'cached_tokens': True, 'cache_creation_input_tokens': 21,
                                  'kie_cost_micros': 1000, 'extra': 'private'},
        'completion_tokens_details': {'reasoning_tokens': -1},
    })
    assert chat_metrics(completion) == _usage(20)


def test_unusable_historical_counter_does_not_break_report(subject):
    ledger, actor = subject
    pg.reserve(ledger, actor)
    ledger.dispatch(actor)
    ledger.finish(actor, 0, _usage(100, cached_tokens=0))
    with ledger._cursor(actor) as cur:
        cur.execute("""UPDATE desktop_inference SET usage=usage ||
                   '{"cached_tokens":"private","reasoning_tokens":-1,"prompt_tokens_details":{"ignored":"private"},
                    "unknown":"private","cache_creation_input_tokens":900000000000000000000}'::jsonb
                   WHERE id=%s""", (actor.request_id,))
    row, = _rows(ledger, actor)
    assert row['cache_coverage'] == 0 and row['cache_hit_rate'] is None
    assert row['reasoning_tokens'] is None and row['cache_creation_input_tokens'] is None
    assert ledger.status(actor, actor.request_id)['usage'] == _usage(100)


def test_http_receipt_lookup_and_admin_summary_match_settled_receipt(api, subject, monkeypatch):
    from unittest.mock import Mock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.deps import OrgContext, get_org_context
    from api.routes.desktop import DesktopServices, mount_desktop

    ledger, actor = subject
    usage = dict(flow.USAGE, prompt_tokens_details={'cached_tokens': 75000, 'cache_creation_input_tokens': 0},
                 completion_tokens_details={'reasoning_tokens': 91})
    monkeypatch.setattr(flow, 'USAGE', usage)
    result = api.client.post(flow.PATH, json=flow.QUESTION)
    assert result.status_code == 200 and result.json()['usage'] == usage
    request_id = result.headers['X-Request-Id']
    # New HTTP application and separate session, sharing only the original database.
    app = FastAPI()
    sessions = Mock()
    sessions.access.return_value = actor.user_id
    config = DesktopServices(sessions=sessions, identity=Mock(), sms=Mock(), wecom=Mock(),
                             catalog=Mock(), ledger=ledger, enforce_limit=Mock(), chat=Mock(), images=Mock())
    mount_desktop(app, config)
    app.dependency_overrides[get_org_context] = lambda: OrgContext(
        user_id=actor.user_id, org_id=actor.org_id, org_role='owner')
    now = datetime.now(timezone.utc)
    with TestClient(app, headers={'Authorization': 'Bearer new', 'X-Org-Id': actor.org_id}) as client:
        base = '/api/desktop/requests/'
        direct = client.get(base + request_id)
        found = client.get(base + 'lookup', headers={'X-Original-Path': flow.PATH, 'Idempotency-Key': 'round-1'})
        assert found.status_code == direct.status_code == 200
        priced = dict(usage, bailian_cost_nano_cny=83_500_000, bailian_cost_micros=2_385_714,
                      bailian_carry_micros=385_714)
        assert found.json() == direct.json() == dict(request_id=request_id, actual=2, phase='confirmed', usage=priced)
        end = '/api/org/desktop/usage'
        report = client.get(end, params={'since': (now - timedelta(minutes=5)).isoformat(), 'until': now.isoformat()})
        row, = report.json()['data']
        assert row['bailian_cost_nano_cny'] == 83_500_000 and row['bailian_priced_requests'] == 1
        assert row['bailian_baseline_nano_cny'] == 112_000_000
        assert row['bailian_cost_micros'] == 2_385_714
        assert row['cache_hit_rate'] == 0.75 and row['cache_coverage'] == 1
        assert row['cache_creation_input_tokens'] == 0 and row['reasoning_tokens'] == 91
        assert row['requests'] == 1 and row['credits'] == 2 and row['kie_credits'] is None
        assert client.get(end, params={'since': (now - timedelta(days=32)).isoformat(),
                                       'until': now.isoformat()}).status_code == 400
    assert len(api.calls) == 1
