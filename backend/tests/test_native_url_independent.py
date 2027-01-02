"""Exercise native templates at the personal KIE wire boundary. No network model."""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from services.desktop_catalog import ChatModel
from services.desktop_chat import ChatRequest
from services.desktop_kie_cache import _section_wire
from services.desktop_kie_messages import build_payload
from services.desktop_kie_prefix import snapshot
from tests.test_long_cache import HAIKU, SONNET, isolated, receipt, start  # noqa: F401

FIXTURES = Path(__file__).parent / 'fixtures/openclaw-2026.12.27'


def native_args(model, channel):
    system = json.loads((FIXTURES / 'system.json').read_text())[channel]
    tools = json.loads((FIXTURES / 'tools.json').read_text())
    assert len(tools) == 41
    request = ChatRequest(model=model, max_tokens=128, tools=tools, messages=[
        dict(role='system', content=system), dict(role='user', content='Check synthetic stock')])
    return request.sampling(ChatModel(model, model, 1_000_000, 128_000))


@pytest.mark.parametrize('model', [HAIKU, SONNET])
@pytest.mark.parametrize('channel,turns', [('desktop', 100), ('webchat', 200)])
async def test_native_rolling_tool_results(isolated, channel, turns, model):
    body = native_args(model, channel)
    previous = 0
    for turn in range(turns):
        plan, info = await start(body, model)
        assert info['scope'] == 'personal' and 'rejection_reason' not in info, info
        assert bool(plan) == (turn >= 2), info
        wire = build_payload(model, body)
        assert plan.mark(wire, body)
        if plan:
            point = plan.ticket.target
            assert point.kind == 'tool_result' and point.length > previous
            previous = point.length
            block = wire['messages'][point.message]['content'][point.block]
            assert block['tool_use_id'] == f'call_{turn - 2}'
            assert block.pop('cache_control') == {'type': 'ephemeral'}
        assert ''.join(part['text'] for part in wire['system']) == body['messages'][0]['content']
        assert not any('cache_control' in part for part in wire['system'])
        raw = build_payload(model, body)
        assert wire['tools'] == raw['tools'] and wire['messages'] == raw['messages']
        total = 53000 + turn * 400
        read = total - 800 if turn > 2 else 0
        write = total - 400 - read if plan else 0
        p, r, w, o = (12, 1, 15, 60) if model == HAIKU else (160, 8, 200, 800)
        amount = Decimal((total - read - write) * p + read * r + write * w + 4 * o) / 1_000_000
        await plan.ticket.report(receipt(total, read, write), amount)
        assert plan.ticket.feedback == 'continue'
        call_id = f'call_{turn}'
        body['messages'].extend([
            dict(role='assistant', content=None, tool_calls=[dict(id=call_id, type='function',
                 function=dict(name=body['tools'][0]['function']['name'], arguments='{}'))]),
            dict(role='tool', tool_call_id=call_id, content=f'item {turn} ' + 'stock row ' * 120)])


@pytest.mark.parametrize('original,replacement', [
    ('file:///abs/path', 'file:///private/synthetic.txt'),
    ('file://,', 'file://example.invalid/shared,'),
    ('llms.txt.', 'llms.txt?signature=synthetic.'),
    ('VIDEO_ID', 'VIDEO_ID&token=synthetic'),
    ('www.youtube.com', 'www.youtube.com.example.invalid'),
    ('VIDEO_ID', 'dQw12345678'),
    ('## Runtime', '## Runtime\nhttps://example.invalid/file?X-OSS-Signature=synthetic'),
])
def test_sensitive_or_modified_system_stops_before_history(original, replacement):
    body = native_args(HAIKU, 'webchat')
    text = body['messages'][0]['content']
    assert original in text
    body['messages'][0]['content'] = text.replace(original, replacement)
    wire = _section_wire(build_payload(HAIKU, body))
    info = {}
    points = snapshot(wire, info)
    assert [point.kind for point in points] == ['system']
    assert info['rejected_block_type'] == 'system' and info['rejected_block_index'] == 1
    assert replacement not in str(info)
