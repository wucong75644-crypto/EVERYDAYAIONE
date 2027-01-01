"""XL-01 sanitized supplier figures and mock transport only."""
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import desktop_kie_cache
from services.desktop_kie_models import KIE_CHATS
from services.desktop_kie_provider import stream_kie
from tests.test_desktop_kie_provider import (CLAUDE_REPLY, GPT_REPLY, GPT, HAIKU, SONNET,
                                            TOOL, TEXT, wire)
from tests.test_desktop_kie_route import system, PATH, QUESTION
from tests.test_xl_cache_policy import isolated  # noqa: F401

BRANCH = 'branch_0123456789'
SYSTEM = {'role': 'system', 'content': 'Stable guidance. ' * 600}


@pytest.fixture(autouse=True)
def static_cache_compatibility(monkeypatch):
    """Exercise the original static policy when rolling is explicitly disabled."""
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'kie_rolling_cache_models', '')


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('model,ordinary,explicit', [(SONNET,161,201), (HAIKU,13,19)])
def test_approved_quote_before_one_dispatch(system, monkeypatch, enabled, model, ordinary, explicit):
    client, state = system
    ticket = SimpleNamespace(enabled=enabled, finish=AsyncMock())
    reserve = AsyncMock(return_value=ticket)
    monkeypatch.setattr(desktop_kie_cache, 'reserve', reserve)
    payload = dict(model=model, messages=[SYSTEM, TEXT], max_tokens=420)
    reply = client.post(PATH, json=payload, headers={'X-Cache-Branch': BRANCH})
    assert reply.status_code == 200
    assert len(state['requests']) == 1
    assert state['ledger'].reserve.call_args.args[6] == (explicit if enabled else ordinary)
    assert state['ledger'].finish.call_args.args[1] == Decimal('0.02')
    assert set(state['ledger'].finish.call_args.args[2]) == {'prompt_tokens', 'completion_tokens', 'total_tokens'}
    sent = json.loads(state['requests'][0].content)
    assert sent['system'][0].get('cache_control') == ({'type': 'ephemeral'} if enabled else None)
    assert sent['messages'][0]['content'][0]['text'] == TEXT['content']
    assert '_kie_cache' not in sent
    assert reserve.await_args.args[0] == ('desktop', 'company', 'employee', BRANCH, model, 'kie.messages')
    assert reserve.await_args.kwargs == dict(observation_id='case', observe_usage=True)
    ticket.finish.assert_awaited_once_with(790, {})


@pytest.mark.parametrize('model,branch,extra', [
    (HAIKU, None, ''), (GPT, BRANCH, ''), (SONNET, None, ''), (SONNET, 'bad', ''),
    (SONNET, BRANCH, ' https://example.invalid/path'), (SONNET, BRANCH, ' 2027-01-01'),
    (SONNET, BRANCH, ' data:image/png;base64,'), (SONNET, BRANCH, ' request_id=example'),
])
async def test_no_unverified_price_or_volatile_prefix(monkeypatch, model, branch, extra):
    reserve = AsyncMock()
    monkeypatch.setattr(desktop_kie_cache, 'reserve', reserve)
    args = dict(messages=[dict(SYSTEM, content=SYSTEM['content'] + extra), TEXT])
    actor = SimpleNamespace(org_id='a', user_id='b')
    assert await desktop_kie_cache.plan_cache(model, args, actor, branch, 'original') is None
    reserve.assert_not_awaited()


def test_prefix_identity_and_prices():
    prefix = desktop_kie_cache._prefix
    assert prefix(dict(messages=[TEXT])) is None
    assert prefix(dict(messages=[SYSTEM, TEXT])) == prefix(dict(messages=[SYSTEM, dict(TEXT, content='new')]))
    assert prefix(dict(messages=[SYSTEM, TEXT], tools=[TOOL])) != prefix(dict(messages=[SYSTEM, TEXT]))
    assert KIE_CHATS[GPT].hold(1) == 118
    assert KIE_CHATS[HAIKU].hold(420) == 13
    assert KIE_CHATS[HAIKU].hold(128000, explicit=True) == 26


@pytest.mark.parametrize('model,created,read,cost', [
    (HAIKU, 9351, 0, '0.14'), (HAIKU, 0, 9351, '0.01'),
    (SONNET, 9346, 0, '1.88'), (SONNET, 0, 9346, '0.08'),
])
@pytest.mark.parametrize('stream', [True, False])
async def test_claude_counts_disjoint_usage_only_once(wire, model, created, read, cost, stream):
    usage = dict(input_tokens=22, output_tokens=5, cache_read_input_tokens=read,
                 cache_creation=dict(ephemeral_5m_input_tokens=created, ephemeral_1h_input_tokens=0))
    if stream:
        usage['cache_creation_input_tokens'] = created
        sent = wire([dict(type='message_start', message=dict(usage=usage)),
                     dict(type='message_delta', delta={'stop_reason': 'end_turn'}, usage=usage),
                     dict(type='message_stop', credits_consumed=cost)])
    else:
        sent = wire(dict(CLAUDE_REPLY, usage=usage, credits_consumed=cost))
    args = dict(messages=[SYSTEM, TEXT], max_tokens=100, stream=stream)
    chunks = [c async for c in stream_kie(model, 'fixture', args)]
    assert len(sent) == 1
    assert 'cache_control' not in sent[0][1]['system'][0]
    assert chunks[-1].prompt_tokens_details == dict(cached_tokens=read, cache_creation_input_tokens=created)
    assert chunks[-1].prompt_tokens == 22 + created + read
    assert chunks[-1].completion_tokens == 5
    assert chunks[-1].credits_consumed == Decimal(cost)


@pytest.mark.parametrize('stream', [True, False])
async def test_gpt_cache_is_inclusive_and_preserves_tail(wire, stream):
    usage = dict(input_tokens=5760, output_tokens=30,
                 input_tokens_details=dict(cached_tokens=5632, cache_write_tokens=0),
                 output_tokens_details=dict(reasoning_tokens=10))
    response = dict(GPT_REPLY, usage=usage, credits_consumed='0.03')
    sent = wire([dict(type='response.completed', response=response)] if stream else response)
    text = 'x' * 39000 + ' 837221'
    args = dict(messages=[SYSTEM, dict(TEXT, content=text)], max_tokens=100, stream=stream)
    chunks = [c async for c in stream_kie(GPT, 'fixture', args)]
    assert len(sent) == 1
    body = sent[0][1]
    assert body['input'][-1]['content'][0]['text'] == text
    assert 'cache_control' not in json.dumps(body)
    assert chunks[-1].prompt_tokens == 5760
    assert chunks[-1].prompt_tokens_details == dict(cached_tokens=5632, cache_creation_input_tokens=0)
    assert chunks[-1].completion_tokens_details == dict(reasoning_tokens=10)
    assert chunks[-1].credits_consumed == Decimal('0.03')


@pytest.mark.parametrize('model', [HAIKU, SONNET])
@pytest.mark.parametrize('enabled', [True, False])
async def test_public_prefix_only_at_approved_system_block(wire, monkeypatch, model, enabled):
    from unittest.mock import Mock

    private = AsyncMock()
    monkeypatch.setattr(desktop_kie_cache, 'reserve', private)
    scope = ('approved', 'org', model, 'kie.messages', 'approved-digest')
    approve = Mock(return_value=scope)
    ticket = SimpleNamespace(enabled=enabled, finish=AsyncMock())
    public = AsyncMock(return_value=ticket)
    monkeypatch.setattr(desktop_kie_cache.enterprise_cache, 'approved_scope', approve)
    monkeypatch.setattr(desktop_kie_cache.enterprise_cache, 'reserve_public', public)
    actor = SimpleNamespace(org_id='org', user_id='employee')
    photo = {'type': 'image_url', 'image_url': {'url': 'https://fixture.invalid/private.png'}}
    messages = [SYSTEM, dict(role='system', content='private employee notes'),
                dict(role='user', content=[photo]), dict(role='assistant', content='answer'), TEXT]
    args = dict(messages=messages, tools=[TOOL], tool_choice='required', max_tokens=420)
    plan = await desktop_kie_cache.plan_cache(model, args, actor, BRANCH, 'request')
    assert plan is not None and bool(plan) == enabled
    sent = wire(CLAUDE_REPLY)
    chunks = [c async for c in stream_kie(model, 'fixture', dict(args, _kie_cache=plan))]
    assert len(sent) == 1
    body = sent[0][1]
    assert body['system'][0].get('cache_control') == ({'type': 'ephemeral'} if enabled else None)
    assert json.dumps(body).count('cache_control') == int(enabled)
    assert body['system'][1] == {'type': 'text', 'text': 'private employee notes'}
    assert body['messages'][0]['content'][0]['source']['url'] == photo['image_url']['url']
    assert body['messages'][-1]['content'][0]['text'] == TEXT['content']
    assert body['tools'][0]['input_schema'] == TOOL['function']['parameters']
    assert body['tool_choice'] == {'type': 'any'}
    assert approve.call_count == 2
    for call in approve.call_args_list:
        assert call.args == ('org', model, 'kie.messages', SYSTEM['content'], body['tools'], body['tool_choice'])
    private.assert_not_awaited()
    public.assert_awaited_once_with(scope, 'employee', 'request')
    ticket.finish.assert_awaited_once_with(790, {})
    assert chunks[-1].credits_consumed == Decimal('0.02')


@pytest.mark.parametrize('change', ['system', 'tools', 'choice', 'revoked'])
async def test_public_wire_change_skips_mark_and_feedback(wire, monkeypatch, change):
    from unittest.mock import Mock

    scope = ('org', SONNET, 'kie.messages', 'original')
    approved = Mock(return_value=scope)
    ticket = SimpleNamespace(enabled=True, finish=AsyncMock(), abandon=AsyncMock())
    monkeypatch.setattr(desktop_kie_cache.enterprise_cache, 'approved_scope', approved)
    monkeypatch.setattr(desktop_kie_cache.enterprise_cache, 'reserve_public', AsyncMock(return_value=ticket))
    actor = SimpleNamespace(org_id='org', user_id='employee')
    args = dict(messages=[SYSTEM, TEXT], tools=[TOOL], max_tokens=420)
    plan = await desktop_kie_cache.plan_cache(SONNET, args, actor, BRANCH, 'request')
    if change == 'system':
        args['messages'][0] = dict(SYSTEM, content=SYSTEM['content'] + ' extra')
    if change == 'tools':
        args['tools'] = []
    if change == 'choice':
        args['tool_choice'] = 'none'
    approved.return_value = None
    sent = wire(CLAUDE_REPLY)
    chunks = [c async for c in stream_kie(SONNET, 'fixture', dict(args, _kie_cache=plan))]
    assert len(sent) == 1 and 'cache_control' not in json.dumps(sent[0][1])
    assert approved.call_count == 2
    if change != 'revoked':
        assert approved.call_args_list[0] != approved.call_args_list[1]
    ticket.finish.assert_not_awaited()
    ticket.abandon.assert_awaited_once_with()
    assert chunks[-1].credits_consumed == Decimal('0.02')


async def test_short_first_system_cannot_share_combined_private_suffix(monkeypatch):
    from unittest.mock import Mock

    approved = Mock()
    monkeypatch.setattr(desktop_kie_cache.enterprise_cache, 'approved_scope', approved)
    private = AsyncMock(return_value=SimpleNamespace(enabled=True))
    monkeypatch.setattr(desktop_kie_cache, 'reserve', private)
    actor = SimpleNamespace(org_id='org', user_id='employee')
    args = dict(messages=[dict(SYSTEM, content='tiny'), SYSTEM, TEXT])
    plan = await desktop_kie_cache.plan_cache(SONNET, args, actor, BRANCH, 'request')
    approved.assert_not_called()
    assert plan.public_scope is None
    assert private.await_args.args[0] == ('desktop', 'org', 'employee', BRANCH, SONNET, 'kie.messages')


async def test_real_approval_digest_scopes_only_reviewed_wire(monkeypatch):
    from core.config import get_settings
    from services import enterprise_cache
    from services.desktop_kie_messages import build_payload

    actor = SimpleNamespace(org_id='org', user_id='member')
    args = dict(messages=[SYSTEM, dict(SYSTEM, content='private'), TEXT], max_tokens=420, tools=[TOOL])
    payload = build_payload(HAIKU, args)
    digest = enterprise_cache.approval_digest(
        'org', HAIKU, 'kie.messages', SYSTEM['content'], payload['tools'], payload['tool_choice'])
    monkeypatch.setattr(get_settings(), 'enterprise_cache_enabled', True)
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', digest)
    public = AsyncMock(return_value=SimpleNamespace(enabled=True))
    private = AsyncMock(return_value=SimpleNamespace(enabled=False))
    monkeypatch.setattr(enterprise_cache, 'reserve_public', public)
    monkeypatch.setattr(desktop_kie_cache, 'reserve', private)
    plan = await desktop_kie_cache.plan_cache(HAIKU, args, actor, BRANCH, '1')
    assert plan.public_scope[-1] == digest
    assert plan.mark(payload, args)
    assert 'cache_control' in payload['system'][0] and 'cache_control' not in payload['system'][1]
    assert not plan.mark(build_payload(HAIKU, dict(args, tool_choice='none')), args)
    other = SimpleNamespace(org_id='other', user_id='member')
    for model, principal, changes in [(SONNET, actor, {}), (HAIKU, other, {}), (HAIKU, actor, {'tools': []})]:
        fallback = await desktop_kie_cache.plan_cache(model, dict(args, **changes), principal, BRANCH, '2')
        assert fallback.public_scope is None
    public.assert_awaited_once()
    assert private.await_count == 3


@pytest.mark.parametrize('model', [SONNET, HAIKU])
async def test_legacy_public_admission_isolated_redis(monkeypatch, isolated, wire, model):
    from core.config import get_settings
    from services import enterprise_cache

    digest = enterprise_cache.approval_digest('org', model, 'kie.messages', SYSTEM['content'])
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', digest)
    private = AsyncMock()
    monkeypatch.setattr(desktop_kie_cache, 'reserve', private)
    for i, user in enumerate(('A', 'A', 'B', 'C', 'D')):
        actor = SimpleNamespace(org_id='org', user_id=user)
        args = dict(messages=[SYSTEM, dict(SYSTEM, content='private' + user), TEXT], max_tokens=420)
        plan = await desktop_kie_cache.plan_cache(model, args, actor, None, str(i))
        assert plan.public_scope[-1] == digest and bool(plan) == (i >= 3)
        usage = dict(input_tokens=22 if plan else 9370, output_tokens=5,
                     cache_read_input_tokens=9346 if i == 4 else 0,
                     cache_creation_input_tokens=9346 if i == 3 else 0)
        sent = wire(dict(CLAUDE_REPLY, usage=usage))
        chunks = [c async for c in stream_kie(model, 'fixture', dict(args, _kie_cache=plan))]
        assert len(sent) == i + 1 and chunks[-1].credits_consumed == Decimal('0.02')
        assert ('cache_control' in sent[-1][1]['system'][0]) == bool(plan)
        assert sent[-1][1]['system'][1] == dict(type='text', text='private' + user)
    for branch in ('', 'invalid', 'x' * 129):
        assert await desktop_kie_cache.plan_cache(model, args, actor, branch, '5') is None
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', '')
    assert await desktop_kie_cache.plan_cache(model, args, actor, None, '6') is None
    private.assert_not_awaited()


@pytest.mark.parametrize('native,expected', [
    ({}, {'cached_tokens': 4300, 'cache_creation_input_tokens': 30}),
    ({'cached_tokens': 0}, {'cached_tokens': 0, 'cache_creation_input_tokens': 30}),
    ({'cache_write_tokens': 0}, {'cached_tokens': 4300, 'cache_creation_input_tokens': 0}),
])
async def test_gpt_usage_aliases_do_not_double_count(wire, native, expected):
    usage = dict(input_tokens=5760, output_tokens=30, input_tokens_details=native,
                 prompt_tokens_details={'cached_tokens': 4300, 'cache_write_tokens': 30})
    wire(dict(GPT_REPLY, usage=usage))
    args = dict(messages=[TEXT], max_tokens=100)
    chunks = [c async for c in stream_kie(GPT, 'fixture', args)]
    assert chunks[-1].prompt_tokens == 5760
    assert chunks[-1].prompt_tokens_details == expected


def test_legacy_route_uses_only_approved_public_block(system, monkeypatch):
    from core.config import get_settings
    from services import enterprise_cache

    client, state = system
    digest = enterprise_cache.approval_digest('company', SONNET, 'kie.messages', SYSTEM['content'])
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', digest)
    ticket = SimpleNamespace(enabled=True, finish=AsyncMock())
    public = AsyncMock(return_value=ticket)
    monkeypatch.setattr(enterprise_cache, 'reserve_public', public)
    payload = dict(model=SONNET, messages=[SYSTEM, TEXT], max_tokens=420)
    for headers in ({}, {'X-Cache-Branch': 'bad'}, {'X-Cache-Branch': ''},
                    [('X-Cache-Branch', BRANCH), ('X-Cache-Branch', BRANCH)]):
        reply = client.post(PATH, json=payload, headers=headers)
        assert reply.status_code == 200
        body = json.loads(state['requests'][-1].content)
        assert ('cache_control' in body['system'][0]) == (not headers)
        assert state['ledger'].reserve.call_args.args[6] == (161 if headers else 201)
    assert len(state['requests']) == 4
    public.assert_awaited_once()
