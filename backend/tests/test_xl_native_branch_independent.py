"""Stock OpenClaw declarations, synthetic history, isolated admission and receipts."""
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import get_settings
from services.desktop_catalog import ChatModel
from services.desktop_chat import ChatRequest
from services.desktop_kie_messages import build_payload
from services.enterprise_cache import approval_digest
from tests.test_long_cache import ACTOR, HAIKU, SONNET, isolated, receipt, start  # noqa: F401


@pytest.mark.parametrize('model', [HAIKU, SONNET])
async def test_approved_stock_tools_preserve_personal_history(isolated, monkeypatch, model):
    tools = json.loads((Path(__file__).parent / 'fixtures/openclaw-2026.12.27/tools.json').read_text())
    assert len(tools) == 41
    base = 'https://docs.openclaw.ai/tools\n' + 'stable rules. ' * 99 + '\n'
    system = base + '## Workspace\nprivate simulation'
    req = ChatRequest(model=model, max_tokens=128, tools=tools, messages=[
        dict(role='system', content=system), dict(role='user', content='Run synthetic inventory')])
    body = req.sampling(ChatModel(model, model, 1_000_000, 128_000))
    first = build_payload(model, body)
    digest = approval_digest(ACTOR.org_id, model, 'kie.messages', base, first['tools'], first.get('tool_choice'))
    monkeypatch.setattr(get_settings(), 'enterprise_cache_approvals', digest)
    legacy, info = await start(body, model, branch=None)
    assert info['scope'] == 'public' and not legacy
    await legacy.ticket.finish(15000, dict(cached_tokens=0, cache_creation_input_tokens=0))
    other = SimpleNamespace(org_id='other-organization', user_id=ACTOR.user_id)
    assert (await start(body, model, branch=None, actor=other))[0] is None
    lengths = []
    for turn in range(20):
        plan, info = await start(body, model)
        assert info['scope'] == 'personal' and bool(plan) == (turn >= 2), info
        wire = build_payload(model, body)
        assert plan.mark(wire, body)
        assert ''.join(block['text'] for block in wire['system']) == system
        assert wire['tools'] == first['tools']
        if plan:
            target = plan.ticket.target
            assert 0 <= target.message < len(wire['messages']) - 1
            marked = wire['messages'][target.message]['content'][target.block]
            assert marked.pop('cache_control') == dict(type='ephemeral')
            lengths.append(target.length)
        assert wire['messages'] == build_payload(model, body)['messages']
        total = 15000 + 1000 * turn
        read = total - 2000 if turn > 2 else 0
        write = total - 1000 - read if plan else 0
        p, r, w, o = (12, 1, 15, 60) if model == HAIKU else (160, 8, 200, 800)
        cost = Decimal((total - read - write) * p + read * r + write * w + 4 * o) / 1_000_000
        await plan.ticket.report(receipt(total, read, write), cost)
        assert plan.ticket.feedback == 'continue'
        call_id = f'call_{turn}'
        body['messages'].extend([
            dict(role='assistant', content=None, tool_calls=[dict(id=call_id, type='function',
                 function=dict(name=tools[0]['function']['name'], arguments='{}'))]),
            dict(role='tool', tool_call_id=call_id, content=f'item {turn} ' + 'stable synthetic ' * 250)])
    assert len(lengths) == 18 and lengths == sorted(set(lengths))
    cold, info = await start(body, model, actor=other)
    assert not cold and info['change'] == 'initial'
    await cold.ticket.abandon()
