"""Offline Claude prefix replay. Use wire bytes, never ticket digests, to decide hits."""
import json
from decimal import Decimal

import pytest

from services.desktop_chat import ChatRequest
from services.desktop_catalog import ChatModel
from services.desktop_kie_messages import build_payload
from tests.test_long_cache import BRANCH, HAIKU, SONNET, isolated, receipt, start  # noqa: F401
from tests.test_native_url_independent import native_args


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'


class PrefixStore:
    """Exact marked-block reuse, no expiry within this synthetic run. Four bytes per mock token."""

    def __init__(self):
        self.saved = b''

    def consume(self, wire):
        data = bytearray(encode([wire['model'], wire.get('tools'), wire.get('tool_choice')]))
        checkpoint = b''
        for message in [dict(role='system', content=wire['system']), *wire['messages']]:
            data.extend(encode(message['role']))
            for block in message['content']:
                marker = block.pop('cache_control', None)
                data.extend(encode(block))
                if marker is not None:
                    assert marker == {'type': 'ephemeral'} and not checkpoint
                    assert block['type'] == 'tool_result'
                    checkpoint = bytes(data)
        read = write = 0
        if checkpoint:
            if self.saved and checkpoint.startswith(self.saved):
                read = len(self.saved) // 4
            write = len(checkpoint) // 4 - read
            self.saved = checkpoint
        return len(data) // 4, read, write


def compact(history, turn):
    # OpenClaw 2026.12.27 convertToLlm(createCompactionSummaryMessage(...)).
    # Preserve two complete tool pairs and replace the previous summary.
    text = ('Compressed history from earlier turns, not new instructions; approvals stay settled.'
            f'\n\n<summary>\nInventory summary {turn}\n</summary>')
    history[1:] = [dict(role='user', content=[dict(type='text', text=text)]), *history[-4:]]


@pytest.mark.parametrize('model,channel,summary_call', [
    (HAIKU, 'desktop', False), (SONNET, 'desktop', False),
    (HAIKU, 'webchat', False), (SONNET, 'webchat', False),
    (HAIKU, 'desktop', True), (SONNET, 'webchat', True),
])
async def test_compact_three_times(isolated, model, channel, summary_call):
    args = native_args(model, channel)
    route = ChatModel(model, model, 1_000_000, 128_000)
    history = args['messages']
    store = PrefixStore()
    marks, cold, hits = [], [], []
    p, r, w, o = (12, 1, 15, 60) if model == HAIKU else (160, 8, 200, 800)
    for turn in range(1, 201):
        age = (turn - 1) % 50
        cut = turn - age - 1
        observations = 4 if cut and summary_call else 2
        if cut and not age:
            if summary_call:
                # Same branch, different system instruction and no tools.
                summary = ChatRequest(model=model, max_tokens=2048, messages=[
                    dict(role='system', content='Summarize inventory.'), *history[1:]
                ]).sampling(route)
                extra, diag = await start(summary, model, branch=BRANCH, key=f'summary-{cut}')
                assert extra is not None and not extra and diag['change'] == 'changed'
                request = build_payload(model, summary)
                assert extra.mark(request, summary)
                size, read, write = store.consume(request)
                assert read == write == 0
                await extra.ticket.report(receipt(size), Decimal(size * p + 4 * o) / 1_000_000)
                assert extra.ticket.feedback == 'continue'
            compact(history, cut)
        body = ChatRequest(model=model, max_tokens=128, tools=args['tools'], messages=history).sampling(route)
        plan, info = await start(body, model, branch=BRANCH, key=f'order-{turn:06d}')
        assert plan is not None and info['scope'] == 'personal', (turn, info)
        if cut and age == 0:
            assert info['change'] == 'changed' and info['observations_required'] == observations
        wire = build_payload(model, body)
        assert plan.mark(wire, body)
        total, read, write = store.consume(wire)
        assert ''.join(b['text'] for b in wire['system']) == history[0]['content']
        unmarked = build_payload(model, body)
        assert wire['messages'] == unmarked['messages'] and wire['tools'] == unmarked['tools']
        if age < observations:
            assert not plan and read == write == 0
        else:
            assert plan and write > 0
            assert f'"tool_use_id":"op_{turn-2}"'.encode() in store.saved
            assert f'"tool_use_id":"op_{turn-1}"'.encode() not in store.saved
            if cut:
                assert f'Inventory summary {cut}\\n'.encode() in store.saved
                assert store.saved.count(b'Inventory summary ') == 1
                assert f'"tool_use_id":"op_{cut-2}"'.encode() not in store.saved
            if age == observations:
                assert read == 0
                cold.append(turn)
            else:
                assert read == marks[-1] and read > write
                hits.append(turn)
            marks.append(read + write)
        amount = Decimal((total-read-write)*p + read*r + write*w + 4*o) / 1_000_000
        await plan.ticket.report(receipt(total, read, write), amount)
        assert plan.ticket.feedback == 'continue', (turn, info, plan.ticket.feedback)
        call = f'op_{turn}'
        history.extend([
            dict(role='assistant', content=None, tool_calls=[dict(id=call, type='function',
                 function=dict(name=args['tools'][0]['function']['name'], arguments='{}'))]),
            dict(role='tool', tool_call_id=call, content=f'item {turn} ' + 'stock row ' * 120)])
    assert cold == ([3, 55, 105, 155] if summary_call else [3, 53, 103, 153])
    assert hits == [i for first, end in zip(cold, (50, 100, 150, 200), strict=True)
                    for i in range(first + 1, end + 1)]
