"""Isolated Redis socket, synthetic inputs, no provider credentials."""
import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis

from core.redis import RedisClient
from services.model_cache_policy import reserve, beneficial
from services.adapters.dashscope.prefix_cache import admit_prefix
from services.adapters.dashscope.responses import chat_messages


@pytest.fixture
async def isolated(monkeypatch):
    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("requires local Redis executable")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        sock = Path(root)/'cache.sock'
        with subprocess.Popen([binary, '--port', '0', '--unixsocket', str(sock),
                               '--save', '', '--appendonly', 'no', '--dir', root],
                              stdout=subprocess.DEVNULL) as proc:
            try:
                for _ in range(100):
                    if sock.exists():
                        break
                    await asyncio.sleep(.02)
                client = Redis(unix_socket_path=str(sock), decode_responses=True)
                async with client:
                    await client.ping()
                    monkeypatch.setattr(RedisClient, 'get_client', AsyncMock(return_value=client))
                    yield client
            finally:
                proc.terminate()


@pytest.mark.asyncio
async def test_real_redis_guard(isolated):
    scope = ('desktop','org','user','branch','model','protocol')
    async def take(i, s=scope):
        return await reserve(s, 'stable', observation_id=str(i), observe_usage=True)
    for i in (1, 2):
        t = await take(i)
        assert not t.enabled
        await t.finish(10000, {'cached_tokens': 0})
        assert not (await take(i)).enabled
    contenders = await asyncio.gather(*(take(i) for i in range(3, 13)))
    winner, = [t for t in contenders if t.enabled]
    for pos in range(len(scope)):
        assert not (await take(15, scope[:pos]+('different',)+scope[pos+1:])).enabled
    await winner.finish(10000, {'cached_tokens':0,'cache_creation_input_tokens':10000})
    for i, read, write in [(14,10000,200),(15,10200,300),(16,0,10000),(17,0,10000)]:
        t = await take(i)
        assert t.enabled
        await t.finish(read+write, {'cached_tokens':read,'cache_creation_input_tokens':write})
    assert not (await take(18)).enabled
    assert not (await reserve(scope, 'changed')).enabled
    assert await isolated.ttl(t.key) > 3500
    await isolated.delete(t.key)
    assert not (await take(19)).enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('read', [0, 4746, None])
async def test_eligible_flash_prefix_only(isolated, monkeypatch, read):
    ctx = SimpleNamespace(model_id='qwen3.8-flash', cache_scope=('org','user','branch'))
    monkeypatch.setattr('services.model_gateway.get_model_attempt_context', lambda:ctx)
    for i in range(3):
        ctx.request_id=str(i)
        messages=[{'role':'system','content':[{'type':'text','text':'规则 ' * 500,
                   'cache_control':{'type':'ephemeral'}}]}, {'role':'user','content':str(i)}]
        body={'model':ctx.model_id,'messages':chat_messages(messages,cache=False)}
        t = await admit_prefix(body,messages,True)
        assert t.enabled == (read == 0 and i == 2)
        assert ('cache_control' in body['messages'][0]['content'][0]) == t.enabled
        assert body['messages'][1] == messages[1]
        await t.finish(4771, {'cached_tokens':read} if read is not None else {})


def test_economics():
    assert beneficial(80,125,10,1)
    assert beneficial(160,200,8,1)
    assert not beneficial(80,125,10,0)
    assert not beneficial(80,125,10,1,alternative=135)


def test_report_separates_costs_and_rejects_incomplete_totals():
    import json
    from decimal import Decimal
    from scripts.cache_cost_report import report, parse_rates
    rates = parse_rates({'qwen3.8-flash':dict(ordinary='.80', write='1.25', read='.10', output='0')})
    event = dict(provider='dashscope', protocol='dashscope.responses', model='qwen3.8-flash',
                 task_kind='website_chat', source='server', prompt_tokens=4801,
                 completion_tokens=0, cached_tokens=0, uncached_tokens=8,
                 cache_creation_input_tokens=4793)
    lines = ['LLM_CACHE_USAGE '+json.dumps(event)] * 2
    rows = report(lines, rates)['groups']
    assert rows[0]['estimated_cny'] == Decimal('0.01199530')
    assert rows[0]['zero_reads'] == 2
    assert rows[0]['vs_uncached_input_cny'] < 0
    event.update(uncached_tokens=None, cached_tokens=None)
    lines.append('LLM_CACHE_USAGE '+json.dumps(event))
    event.update(provider='kie',protocol='kie.messages',model='claude-sonnet-5-6',kie_credits='1.88')
    lines.append('LLM_CACHE_USAGE '+json.dumps(event))
    kie = parse_rates({'claude-sonnet-5-6': dict(ordinary='160', output='800')}, ('ordinary', 'output'))
    a, b = report(lines, rates, kie)['groups']
    assert a['coverage'] == 2/3 and b['coverage'] == 0
    assert b['negative_savings'] and b['vs_uncached_credits'] == Decimal('-1.11184')
    assert 'estimated_cny' not in a and a['zero_reads'] == 2
    assert b['kie_credits'] == Decimal('1.88') and 'estimated_cny' not in b


@pytest.mark.asyncio
async def test_abandon_before_dispatch_without_owner_leak(isolated):
    scope = ('test', 'branch')
    for i in range(2):
        await reserve(scope, 'prefix', observation_id=str(i))
    first = await reserve(scope, 'prefix', observation_id='third')
    assert first.enabled
    await first.abandon()
    next_ticket = await reserve(scope, 'prefix', observation_id='fourth')
    assert next_ticket.enabled
    await first.abandon()
    assert not (await reserve(scope, 'prefix', observation_id='fifth')).enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('model,ordinary,prefix', [('claude-sonnet-5-6',9370,9346),
                                                   ('claude-haiku-5-5',9369,9351)])
async def test_claude_real_policy_with_synthetic_receipts(isolated, model, ordinary, prefix, monkeypatch):
    # Exercise the legacy static ticket and its finish() lifecycle on rollback.
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), "kie_rolling_cache_models", "")
    from services.desktop_kie_cache import plan_cache
    from services.desktop_kie_messages import build_payload
    actor = SimpleNamespace(user_id='u', org_id='org')
    system = {'role':'system', 'content':'Stable guidance. '*600}
    for index, (total, read, write) in enumerate([
            (ordinary,0,0), (ordinary,0,0), (prefix+22,0,prefix), (prefix+22,prefix,0)]):
        args = dict(messages=[system, {'role':'user','content':str(index)}],
                    max_tokens=420, stream=True)
        plan = await plan_cache(model,args,actor,'branch_0123456789',str(index))
        payload = build_payload(model, args)
        plan.mark(payload,args)
        assert ('cache_control' in payload['system'][-1]) == (index >= 2)
        assert payload['messages'][-1]['content'][0]['text'] == str(index)
        await plan.ticket.finish(total,dict(cached_tokens=read,cache_creation_input_tokens=write))
    changed = dict(args, tools=[{'type':'function','function':{'name':'weather'}}])
    assert not await plan_cache(model,changed,actor,'branch_0123456789','5')


def test_invalid_read_does_not_inflate_report():
    from scripts.cache_cost_report import report
    row = 'LLM_CACHE_USAGE {"provider":"dashscope","model":"q","source":"server","task_kind":"task","protocol":"chat","prompt_tokens":100,"cached_tokens":200}'
    assert report([row],{}) == {'invalid':1,'groups':[]}
