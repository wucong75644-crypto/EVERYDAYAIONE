"""Synthetic tasks and supplier receipts, isolated Redis, never a live API."""
import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.config import get_settings
from services.desktop_kie_cache import plan_cache
from services.desktop_kie_messages import build_payload
from services.desktop_kie_provider import stream_kie
from services.desktop_kie_rolling import RollingTicket
from tests.test_desktop_kie_provider import HAIKU, SONNET, TOOL, TEXT, CALL, CLAUDE_REPLY, wire
from tests.test_xl_cache_policy import isolated

ACTOR = SimpleNamespace(org_id="synthetic-org", user_id="synthetic-employee")
BRANCH = 'b' * 64
SYSTEM = {'role':'system','content': 'https://docs.openclaw.ai/tools ' + 'guide ' * 906}


def task():
    return dict(max_tokens=128, messages=[SYSTEM, TEXT], tools=[
        dict(TOOL, function=dict(TOOL['function'], name=f'tool_{i}', description='Read local files. ' * 70))
        for i in range(17)])


@pytest.fixture
def enable(monkeypatch):
    monkeypatch.setattr(get_settings(), 'kie_rolling_cache_models', HAIKU + ',' + SONNET)


async def start(args, model=SONNET, branch=BRANCH, actor=ACTOR, key=None):
    info = {}
    p = await plan_cache(model, args, actor, branch, key or str(uuid4()), diagnostic=info)
    return p, info


def receipt(prompt=9000, read=0, write=0):
    return dict(prompt_tokens=prompt, completion_tokens=4, prompt_tokens_details={
        'cached_tokens':read, 'cache_creation_input_tokens':write})


async def warm(args):
    for i in range(2):
        plan, info = await start(args)
        assert not plan and info['reason'] == 'insufficient_reuse'
        await plan.ticket.report(receipt(), Decimal('1.44'))


@pytest.mark.asyncio
@pytest.mark.parametrize('model,turns', [(HAIKU, 20), (SONNET, 50)])
async def test_long_task(isolated, wire, model, turns):
    args = task()
    sizes = []
    for i in range(turns):
        plan, info = await start(args, model)
        assert bool(plan) == (i >= 2), info
        total = 5000 * (i + 1)
        read = 5000 * (i - 1) if i >= 3 else 0
        write = 10000 if i == 2 else 5000 if i > 2 else 0
        usage = dict(input_tokens=total-read-write, output_tokens=4,
                     cache_read_input_tokens=read, cache_creation_input_tokens=write)
        p, w, r, o = (12,15,1,60) if model == HAIKU else (160,200,8,800)
        amount = (p * usage['input_tokens'] + r * read + w * write + o * 4) / 1e6
        sent = wire(dict(CLAUDE_REPLY, usage=usage, credits_consumed=str(round(amount, 6))))
        chunks = [c async for c in stream_kie(model, 'fixture', dict(args, _kie_cache=plan,
                         _kie_order=str(uuid4()), _kie_decision=info))]
        assert chunks[-1].prompt_tokens == total and len(sent) == i + 1
        assert plan.ticket.feedback == 'continue'
        payload = sent[-1][1]
        if plan:
            assert info['change'] == 'append'
            boundary = plan.ticket.target
            assert boundary.message >= 0 and boundary.message < len(payload['messages']) - 1
            assert payload['messages'][boundary.message]['content'][boundary.block].pop('cache_control') == {'type':'ephemeral'}
            sizes.append(boundary.length)
        assert payload == build_payload(model, args)
        if model == SONNET:
            args['messages'].extend([dict(role='assistant', tool_calls=[dict(CALL,id=f'call_{i}')]),
                dict(role='tool',tool_call_id=f'call_{i}',content='synthetic result ' * 400)])
        else:
            args['messages'].extend([dict(role='assistant',content='ok'),
                                     dict(TEXT,content='synthetic item ' * 500)])
    assert len(set(sizes)) == turns - 2 and sizes == sorted(sizes)
    stored = str(await isolated.hgetall(plan.ticket.key))
    for private in ('synthetic', 'guide ', 'tool_', BRANCH, 'openclaw.ai'):
        assert private not in stored
    assert 0 < await isolated.ttl(plan.ticket.key) <= 300


@pytest.mark.asyncio
async def test_isolation_and_lease(enable, isolated):
    args = task()
    await warm(args)
    attempts = await asyncio.gather(*(start(args) for _ in range(32)))
    [winner] = [p for p, _ in attempts if p]
    assert sum(d['reason']=='concurrent_write' for _,d in attempts) == 31
    for change in [dict(branch='x'*64), dict(model=HAIKU),
                   dict(actor=SimpleNamespace(org_id='other',user_id=ACTOR.user_id)),
                   dict(actor=SimpleNamespace(org_id=ACTOR.org_id,user_id='other'))]:
        fresh, info = await start(args, **change)
        assert not fresh and info['change'] == 'initial'
        await fresh.ticket.abandon()
    await winner.ticket.report(receipt(write=8900), Decimal('1.80'))
    await isolated.hset(winner.ticket.key, 'updated', 1)
    stale, info = await start(args)
    assert not stale and info['change'] == 'initial'
    await stale.ticket.abandon()


@pytest.mark.asyncio
@pytest.mark.parametrize('what', ['tools', 'edit', 'compressed'])
async def test_revalidation(enable, isolated, what):
    args = task()
    await warm(args)
    plan, _ = await start(args)
    if what == 'tools':
        args['tools'].pop()
    elif what == 'edit':
        args['messages'][1] = dict(TEXT,content='changed')
    else:
        args['messages'] = [dict(TEXT,content='compressed')]
    assert not plan.mark(build_payload(SONNET,args), args)
    await plan.ticket.abandon()
    # An unsent attempt discards its prior snapshot. Repeat ordinary observation.
    await warm(task())
    new, info = await start(args)
    assert not new and info['reason'] == 'history_changed'
    await new.ticket.abandon()


@pytest.mark.asyncio
@pytest.mark.parametrize('data,cost,why', [
    (receipt(write=8900),'1.8','zero_reuse'),
    (receipt(read=8000),'1.6','negative_savings'),
    (dict(prompt_tokens=9000,completion_tokens=4),'1.4','unknown'),
    (receipt(read=8000,write=2000),'1.4','unknown')])
async def test_pause(enable, isolated, data, cost, why):
    args = task()
    await warm(args)
    p, _ = await start(args)
    await p.ticket.report(receipt(write=8900), Decimal('1.80'))
    p, _ = await start(args)
    assert p
    await p.ticket.report(data, Decimal(cost))
    assert p.ticket.feedback == why
    assert not await isolated.hexists(p.ticket.key, 'rolling')
    assert 3500 < await isolated.ttl(p.ticket.key) <= 3600
    await isolated.expire(p.ticket.key, 30)
    again, info = await start(args)
    assert 0 < await isolated.ttl(p.ticket.key) <= 30
    assert again is None and info['reason'] == 'temporarily_suspended'


@pytest.mark.asyncio
async def test_redis_down(enable, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr('core.redis.RedisClient.get_client', AsyncMock(side_effect=ConnectionError))
    p, info = await start(task())
    assert p is None and info['reason'] == 'unavailable'


@pytest.mark.asyncio
async def test_defaults_and_rollback(monkeypatch):
    from services.desktop_kie_rolling import enabled
    assert enabled(HAIKU) and enabled(SONNET)
    assert not enabled("gpt-6-1-terra")
    monkeypatch.setattr(get_settings(), "kie_rolling_cache_models", "")
    assert not enabled(HAIKU) and not enabled(SONNET)
    p, _ = await start(task())
    assert p is None


@pytest.mark.parametrize("name", ["refresh_token", "client_secret", "Authorization", "Cookie", "sessionToken"])
def test_sensitive_json_stops_at_tool_input(name):
    from services.desktop_kie_prefix import snapshot
    args = task()
    args["messages"].extend([dict(role="assistant", tool_calls=[CALL]),
                             dict(role="tool", tool_call_id="order", content=json.dumps({name:"synthetic"})),
                             TEXT])
    points = snapshot(build_payload(SONNET, args))
    assert points[-1].kind == "tool_use"


@pytest.mark.asyncio
async def test_terra_automatic_prefix_survives_twenty_tool_turns():
    from tests.test_desktop_kie_provider import GPT
    args = dict(messages=[SYSTEM, TEXT], tools=[TOOL], max_tokens=128, stream=True)
    prior = []
    for i in range(20):
        plan, _ = await start(args, GPT)
        assert plan is None
        body = build_payload(GPT, args)
        assert body['input'][:len(prior)] == prior
        assert not {'cache_control', 'previous_response_id', 'prompt_cache_key'} & body.keys()
        if i:
            call, result = body['input'][-2:]
            assert call['call_id'] == result['call_id'] == f'call_{i-1}'
            assert result['output'].endswith(f'end-{i-1}')
        prior = body['input']
        args['messages'].extend([
            dict(role='assistant', content=None, tool_calls=[dict(CALL, id=f'call_{i}')]),
            dict(role='tool', tool_call_id=f'call_{i}', content='item ' * 2000 + f'end-{i}'),
        ])


@pytest.mark.asyncio
@pytest.mark.parametrize('paid_back', [False, True])
async def test_cost_window_restarts_only_after_followup_hit(isolated, paid_back):
    args = task()
    await warm(args)
    first, _ = await start(args)
    await first.ticket.report(receipt(write=8900), Decimal('1.80'))
    if paid_back:
        second, _ = await start(args)
        await second.ticket.report(receipt(read=8500, write=250), Decimal('0.16'))
        assert second.ticket.state['delta'] < 0
    args['messages'][1] = dict(TEXT, content='new summary')
    changed, info = await start(args)
    assert not changed and info['reason'] == 'history_changed'
    await changed.ticket.report(receipt(), Decimal('1.44'))
    if not paid_back:
        assert changed.ticket.feedback == 'prefix_changed_after_write'
        assert (await start(args))[0] is None
        return
    assert changed.ticket.feedback == 'continue'
    assert changed.ticket.state['delta'] == 0
    stable, _ = await start(args)
    assert not stable
    await stable.ticket.report(receipt(), Decimal('1.44'))
    cold, _ = await start(args)
    assert cold and cold.ticket.target.message == 0
    await cold.ticket.report(receipt(write=8900), Decimal('1.80'))
    hit, _ = await start(args)
    # Earlier savings must not pay for this window's unrecovered premium.
    await hit.ticket.report(receipt(read=2000), Decimal('1.20'))
    assert hit.ticket.feedback == 'negative_savings'


@pytest.mark.asyncio
async def test_multiple_rewrites_require_longer_observation(isolated):
    args = task()
    await warm(args)
    for version in range(3):
        args['messages'][1] = dict(TEXT, content=f'rewritten history {version}')
        plan, info = await start(args)
        assert not plan and info['observations_required'] == (4 if version else 2)
        await plan.ticket.report(receipt(), Decimal('1.44'))
    for i in range(3):
        plan, info = await start(args)
        assert not plan and info['observations_required'] == 4
        await plan.ticket.report(receipt(), Decimal('1.44'))
    plan, _ = await start(args)
    assert plan
    await plan.ticket.abandon()


@pytest.mark.asyncio
async def test_abandon_after_cold_write_keeps_cost_guard(isolated):
    args = task()
    await warm(args)
    cold, _ = await start(args)
    await cold.ticket.report(receipt(write=8900), Decimal('1.80'))
    pending, _ = await start(args)
    await pending.ticket.abandon()
    args['messages'][1] = dict(TEXT, content='new summary')
    for _ in range(5):
        plan, info = await start(args)
        assert plan is None and info['reason'] == 'temporarily_suspended'
    assert not await isolated.hexists(cold.ticket.key, 'rolling')
