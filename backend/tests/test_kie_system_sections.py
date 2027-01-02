"""Synthetic wire boundaries and per-call private grant expiry."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.config import get_settings
from services import desktop_workspace as ws
from services.desktop_kie_messages import build_payload
from services.enterprise_cache import approval_digest
from tests.test_long_cache import HAIKU, task, start, receipt, isolated  # noqa: F401


BASE = 'https://docs.openclaw.ai/tools\n' + 'stable rule. ' * 100 + '\n'


def sample(name):
    body = task()
    body['messages'][0] = dict(role='system', content=BASE + '## Workspace\n' + name)
    body['messages'][1] = dict(role='user', content=[dict(type='image_url', image_url={
        'url': 'https://private.invalid/' + name})])
    return body


async def test_personal_partial_system_and_changing_media(isolated):
    for i in range(5):
        body = sample(f'workspace{i}')
        plan, info = await start(body, HAIKU)
        assert bool(plan) == (i >= 2), info
        wire = build_payload(HAIKU, body)
        assert plan.mark(wire, body)
        assert ''.join(b['text'] for b in wire['system']) == body['messages'][0]['content']
        assert wire['messages'] == build_payload(HAIKU, body)['messages']
        if plan:
            assert wire['system'][0]['text'] == BASE
            assert 'cache_control' in wire['system'][0] and 'cache_control' not in wire['system'][1]
        await plan.ticket.report(receipt(read=7200 if i > 2 else 0, write=7200 if i == 2 else 0),
                                 Decimal('0.04' if i > 2 else '0.13' if i == 2 else '0.11'))
        assert plan.ticket.feedback == 'continue'


async def test_public_requires_exact_wire_manifest_and_two_employees(isolated, monkeypatch):
    first = build_payload(HAIKU, sample('one'))
    digest = approval_digest('org', HAIKU, 'kie.messages', BASE, first['tools'], first['tool_choice'])
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', digest)
    for i, name in enumerate(('a', 'a', 'b', 'c')):
        actor = SimpleNamespace(org_id='org', user_id=name)
        body = sample(name)
        plan, info = await start(body, HAIKU, actor=actor, branch=None)
        assert info['scope'] == 'public' and bool(plan) == (i == 3)
        wire = build_payload(HAIKU, body)
        assert plan.mark(wire, body)
        if plan:
            assert wire['system'][0]['text'] == BASE
            assert wire['system'][1] == {'type': 'text', 'text': '## Workspace\n' + name}
            changed = build_payload(HAIKU, body)
            changed['tools'].reverse()
            assert not plan.mark(changed, body)
        await plan.ticket.finish(9000, {'cached_tokens': 0, 'cache_creation_input_tokens': 7200 if plan else 0})
    body['tools'].reverse()
    assert (await start(body, HAIKU, actor=actor, branch=None))[0] is None


@pytest.mark.parametrize('unsafe', ['token=value', 'https://docs.openclaw.ai/?secret=value',
                                    'https://private.invalid/x', 'Bearer abc'])
def test_unsafe_public(unsafe):
    with pytest.raises(ValueError):
        approval_digest('org', HAIKU, 'kie.messages', BASE + unsafe)


def test_workspace_expiry_never_extends(monkeypatch):
    for instant in range(120, 240):
        monkeypatch.setattr(ws, 'time', lambda: instant)
        assert ws._chat_grant_seconds(900) + instant == 1020
        assert ws._chat_grant_seconds(300) == 300
