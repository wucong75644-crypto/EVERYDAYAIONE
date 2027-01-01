"""No supplier I/O. Exercise both the browser-facing route and the final wire."""
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from services import desktop_kie_cache, model_cache_usage
from services.desktop_kie_provider import stream_kie
from tests.test_desktop_kie_cache import SYSTEM, BRANCH
from tests.test_desktop_kie_provider import CLAUDE_REPLY, GPT_REPLY, GPT, HAIKU, SONNET, TEXT, TOOL, wire
from tests.test_desktop_kie_route import system, PATH
from tests.test_xl_cache_policy import isolated


def capture(monkeypatch):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)

    def latest():
        row = log.info.call_args.args[1]
        for sensitive in [BRANCH, "Stable guidance", "show status", "private-tool-result", "inspect_order"]:
            assert sensitive not in row
        return json.loads(row)["cache_decision"]
    return latest


@pytest.fixture(autouse=True)
def static_cache_compatibility(monkeypatch):
    """Exercise the original static policy when rolling is explicitly disabled."""
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), 'kie_rolling_cache_models', '')


@pytest.mark.parametrize("model", [HAIKU, SONNET])
@pytest.mark.parametrize("headers,reason", [
    ([], "missing_branch"), ([("X-Cache-Branch", "bad")], "invalid_branch"),
    ([("X-Cache-Branch", BRANCH)] * 2, "invalid_branch"),
])
def test_legacy_decision(system, monkeypatch, model, headers, reason):
    client, state = system
    latest = capture(monkeypatch)
    response = client.post(PATH, headers=headers, json=dict(model=model, messages=[SYSTEM, TEXT], max_tokens=128))
    assert response.status_code == 200
    decision = latest()
    assert decision["request_id"] == response.headers["X-Request-Id"]
    assert decision["reason"] == reason and not decision["write_requested"]
    if not headers:
        assert decision["public_reason"] == "unapproved_prefix"
    assert decision["outcome"] == "usage_unavailable"
    assert "cache_decision" not in response.text
    [request] = state["requests"]
    assert b"_kie_" not in request.content and b"cache_control" not in request.content


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [SONNET, HAIKU])
async def test_branch_tool_continuation(isolated, wire, monkeypatch, model):
    latest = capture(monkeypatch)
    actor = SimpleNamespace(org_id="company", user_id="employee")
    messages = [SYSTEM, TEXT]
    for i, (read, write, expected) in enumerate([
        (0, 0, "no_write_requested"), (0, 0, "no_write_requested"),
        (0, 9346, "cache_created"), (9346, 0, "cache_hit")
    ]):
        info = {}
        args = dict(messages=messages, tools=[TOOL], max_tokens=128)
        plan = await desktop_kie_cache.plan_cache(model, args, actor, BRANCH, str(i), diagnostic=info)
        assert bool(plan) == (i >= 2)
        usage = dict(input_tokens=9370-read-write, output_tokens=4,
                     cache_read_input_tokens=read, cache_creation_input_tokens=write)
        sent = wire(dict(CLAUDE_REPLY, usage=usage))
        args.update(_kie_cache=plan, _kie_order=str(uuid4()), _kie_decision=info)
        chunks = [c async for c in stream_kie(model, 'fixture', args)]
        assert len(sent) == i + 1 and chunks[-1].prompt_tokens == 9370
        assert ('cache_control' in sent[-1][1]['system'][-1]) == bool(plan)
        assert latest()["outcome"] == expected and latest()["scope"] == "personal"
        assert latest()["write_requested"] == bool(plan)
        assert "cache_control" not in json.dumps(sent[-1][1]['messages'])
        messages.extend([dict(role='assistant', tool_calls=[dict(id=f'call{i}', type='function',
                         function=dict(name='inspect_order', arguments='{}'))]),
                         dict(role='tool', tool_call_id=f'call{i}', content='private-tool-result')])
    for org, user, branch in [('other','employee',BRANCH), ('company','other',BRANCH),
                              ('company','employee',BRANCH+'2')]:
        who = SimpleNamespace(org_id=org, user_id=user)
        fresh = await desktop_kie_cache.plan_cache(model, args, who, branch, 'new')
        assert not fresh and fresh.ticket.reason == 'insufficient_reuse'


@pytest.mark.asyncio
async def test_gpt_zero_and_missing(wire, monkeypatch):
    latest = capture(monkeypatch)
    for fields, outcome in [({}, 'usage_unavailable'), (dict(cached_tokens=0), 'cache_miss'),
                            (dict(cached_tokens=42), 'cache_hit')]:
        wire(dict(GPT_REPLY, usage=dict(input_tokens=8411, output_tokens=55, **fields)))
        args = dict(messages=[SYSTEM, TEXT], max_tokens=128, _kie_order=str(uuid4()))
        assert [c async for c in stream_kie(GPT, 'fixture', args)]
        assert latest()['reason'] == 'automatic' and latest()['outcome'] == outcome
        assert latest()['read_source'] == ('usage' if fields else 'missing')


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix,reason', [
    ('short', 'insufficient_prefix'),
    ('stable ' * 1100 + '2027-01-01', 'unstable_or_oversized'),
])
async def test_distinguish_public_first_block_and_private_total(suffix, reason):
    args = dict(messages=[dict(SYSTEM, content='x' * 1449), dict(SYSTEM, content=suffix), TEXT])
    actor = SimpleNamespace(org_id='company', user_id='employee')
    info = {}
    plan = await desktop_kie_cache.plan_cache(SONNET, args, actor, BRANCH, '1', diagnostic=info)
    assert plan is None and info == dict(scope='personal', reason=reason, public_reason='insufficient_prefix')
