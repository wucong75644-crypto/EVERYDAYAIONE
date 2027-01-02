"""Synthetic personal base promotion on disposable Redis, no live provider."""
from decimal import Decimal

import pytest

from services.desktop_kie_messages import build_payload
from services.desktop_kie_prefix import snapshot
from tests.test_long_cache import HAIKU, SONNET, task, start, receipt, isolated  # noqa: F401


def chat(key):
    args = task()
    args['messages'][1] = dict(role='user', content='private question ' + key)
    return args


@pytest.mark.parametrize('field', ['apiKey', 'api_key', 'Authorization', 'authToken', 'access_token',
                                   'privateKey', 'clientSecret', 'refreshToken', 'session_token'])
def test_metadata_versus_credentials(field):
    body = build_payload(HAIKU, chat('first'))
    tool = body['tools'][9]
    prop = {'type': 'string'}
    tool['input_schema'] = dict(type='object', properties={field: prop}, required=[field])
    assert snapshot(body)
    for keyword in ('default', 'examples', 'enum', 'const'):
        prop[keyword] = 'synthetic-private'
        info = {}
        assert not snapshot(body, info)
        assert info['rejected_tool_index'] == 9
        assert info['rejected_tool_part'] == 'input_schema'
        assert info['rejected_tool_rule'] == 'credential_field'
        assert 'synthetic-private' not in str(info)
        del prop[keyword]


def test_spawn_encoding_anyof_only_on_expected_path():
    body = build_payload(HAIKU, chat('test'))
    tool = body['tools'][9]
    tool['name'] = 'sessions_spawn'
    choices = [dict(type='string', const=s) for s in ('utf8', 'base64')]
    items = dict(type='object', properties={'encoding': {'anyOf': choices}})
    tool['input_schema'] = dict(type='object', properties={'attachments': dict(type='array', items=items)})
    assert snapshot(body)
    choices[0]['default'] = 'private'
    assert not snapshot(body)


@pytest.mark.parametrize('model', [HAIKU, SONNET])
@pytest.mark.parametrize('prompt', [9000, 100000])
async def test_base_only_then_history(isolated, model, prompt):
    async def send(key, target=None, *, read=0, write=0, cost='0.1'):
        args = chat(key)
        plan, info = await start(args, model=model, branch=key * 32)
        assert plan is not None and bool(plan) == bool(target), info
        wire = build_payload(model, args)
        assert plan.mark(wire, args)
        if target:
            assert plan.ticket.target.kind == target
            assert ('cache_control' in wire['system'][0]) == (target == 'system')
            assert ('cache_control' in wire['messages'][0]['content'][0]) == (target == 'text')
        size = prompt if key == 'c' else 9000
        if size == 100000:
            cost = '1.12' if model == HAIKU else '14.91'
        await plan.ticket.report(receipt(prompt=size, read=read, write=write), Decimal(cost))
        assert plan.ticket.feedback == 'continue'
        return plan.ticket

    await send('a')
    await send('b')
    await send('b')
    initial = await send('b', 'system', write=7200)
    await send('b', 'system', read=7200, cost='0.04')
    history = await send('b', 'text', read=7200, write=250, cost='0.04')
    other = await send('c', 'system', read=7200, cost='0.04')
    assert initial.target == other.target and initial.key != other.key
    assert history.target != other.target
    state = await isolated.hgetall(initial.base_key)
    assert 'private' not in str(state) and history.target.digest not in str(state)
    assert 0 < await isolated.ttl(initial.base_key) <= 300
    assert await isolated.get(other.cost_key) is None
    await send('c', 'system', read=7200, cost='0.04')
    await send('c', 'text', read=7200, cost='0.04')
    await isolated.hdel(initial.base_key, 'read_at')
    await send('d')


async def test_pause_is_not_extended_by_ordinary_traffic(isolated):
    plan, _ = await start(chat('a'))
    key = plan.ticket.key
    await plan.ticket.abandon()
    await isolated.hset(key, 'pause', 'poor_reuse')
    await isolated.expire(key, 23)
    blocked, info = await start(chat('a'))
    assert blocked is None and info['reason'] == 'temporarily_suspended'
    assert 0 < await isolated.ttl(key) <= 23


@pytest.mark.parametrize('read,cost,outcome', [
    (100000, '0.11', 'continue'), (7200, '1.13', 'negative_savings'),
    (0, '1.50', 'zero_reuse'), (7200, '1.40', 'negative_savings'),
])
async def test_first_history_premium_requires_immediate_repayment(isolated, read, cost, outcome):
    async def submit(key, read, write, charge, size=9000):
        plan, info = await start(chat(key), model=HAIKU, branch=key * 32)
        assert plan is not None, info
        usage = receipt(prompt=size, read=read, write=write)
        usage['completion_tokens'] = 80
        await plan.ticket.report(usage, Decimal(charge))
        return plan.ticket

    for branch in 'abb':
        await submit(branch, 0, 0, '0.11')
    await submit('b', 0, 7200, '0.13')
    await submit('b', 7200, 0, '0.04')
    for _ in range(2):
        base = await submit('c', 7200, 0, '1.13', 100000)
        assert base.target.kind == 'system' and base.state['repaid']
    advance = await submit('c', 7200, 92800, '1.40', 100000)
    assert advance.target.kind == 'text' and advance.feedback == 'continue'
    assert advance.state['delta'] == 195200
    assert await isolated.get(advance.cost_key) == 'debt:' + advance.owner
    follow = await submit('c', read, 100000 - read, cost, 100000)
    assert follow.feedback == outcome
    assert await isolated.get(advance.cost_key) == (None if outcome == 'continue' else 'pause')
