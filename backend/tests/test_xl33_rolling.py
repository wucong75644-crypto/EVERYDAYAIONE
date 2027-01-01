"""Run native-shaped compaction frames without sending summary labels upstream."""
from copy import deepcopy
from types import SimpleNamespace
from services.desktop_chat import ChatRequest
from decimal import Decimal
from uuid import uuid4

import pytest

from services.desktop_kie_messages import build_payload
from services.desktop_kie_provider import stream_kie
from tests.rebuild_xiaolan_samples import cases
from tests.test_long_cache import start, HAIKU, SONNET, CLAUDE_REPLY, wire, isolated, receipt
from tests.test_desktop_compaction_independent import RATES


def args_for(frame, long=False):
    body = deepcopy(frame['body'])

    if long:
        body['messages'][0]['content'] += 'Follow the inventory workflow. ' * 500
        for msg in body['messages'][1:]:
            if len(msg['content'] or '') >= 256:
                msg['content'] = msg['content'][:6] + ' Inventory item. ' * (len(msg['content']) // 17)
    return ChatRequest.model_validate(body).sampling(SimpleNamespace(
        model_id=body["model"], max_output_tokens=512, tools=True, stream=True))


@pytest.mark.parametrize('model', [SONNET, HAIKU])
@pytest.mark.parametrize('case', 'ABC')
@pytest.mark.parametrize('long', [False, True])
async def test_frames(isolated, wire, model, case, long):
    rows = []
    for frame in cases[case]:
        args = args_for(frame, long)
        key = str(uuid4())
        plan, info = await start(args, model, frame['branch'], key=key)
        i = frame['index']
        rows.append((i, info.get('matched_chars'), info.get('boundary'), info['reason']))
        print('FRAME', model, long, case, *rows[-1])
        assert plan is not None
        expected = build_payload(model, args)
        marked = bool(plan)
        read = 6000 if marked and plan.ticket.state['marked'] else 0
        write = (100 if read else 6000) if marked else 0
        ordinary = 7500 - read - write
        p, w, r, o = RATES[model]
        cost = Decimal(ordinary*p + write*w + read*r + 4*o) / 1000000
        usage = dict(input_tokens=ordinary, output_tokens=4, cache_read_input_tokens=read,
                     cache_creation_input_tokens=write)
        calls = wire(dict(CLAUDE_REPLY, usage=usage, credits_consumed=str(cost)))
        chunks = [c async for c in stream_kie(model, 'mock', dict(
            args, _kie_cache=plan, _kie_order=key, _kie_decision=info))]
        assert chunks[-1].prompt_tokens == 7500
        [(_, payload)] = calls
        calls.clear()
        blocks = payload['system'] + [b for m in payload['messages'] for b in m['content']]
        assert sum(b.pop('cache_control', None) is not None for b in blocks) == int(marked)
        assert payload == expected
    eligible = [i for i, _, _, reason in rows if reason == 'eligible']
    assert eligible == ([] if not long else (
        [3, 4, 10, 11] if case == 'C' else [3, 4, 5, 8, 9, 10, 11]))


@pytest.mark.parametrize('fault', ['unpaid', 'lost', 'unknown', 'expired', 'zero', 'full'])
async def test_double_rewrite_faults(isolated, fault):
    # Synthetic usage only. No retokenization or billing of the sample text.
    marks = []
    for frame in cases['C']:
        i = frame['index']
        plan, info = await start(args_for(frame, True), SONNET, frame['branch'])
        if plan is None:
            assert info['reason'] in ('temporarily_suspended', 'concurrent_write')
            continue
        if plan:
            marks.append(i)
        if i == 3:
            await plan.ticket.report(receipt(write=8900), Decimal('1.80'))
        elif i == 4:
            if fault == 'lost':
                continue  # post-dispatch loss, no receipt or retry
            if fault == 'expired':
                await plan.ticket.report(receipt(read=8500), Decimal('0.16'))
                await isolated.delete(plan.ticket.key)
            elif fault == 'unknown':
                await plan.ticket.report(dict(prompt_tokens=9000, completion_tokens=4), Decimal('1.44'))
                assert plan.ticket.feedback == 'unknown'
            elif fault == 'unpaid':
                await plan.ticket.report(receipt(read=2200), Decimal('1.25'))
                assert plan.ticket.feedback == 'negative_savings'
            elif fault == 'full':
                await plan.ticket.report(receipt(write=8900), Decimal('1.80'))
                assert plan.ticket.feedback == 'zero_reuse'
            else:
                await plan.ticket.report(receipt(), Decimal('1.44'))
                assert plan.ticket.feedback == 'zero_reuse'
        elif plan:
            await plan.ticket.report(receipt(read=8500), Decimal('0.16'))
        else:
            await plan.ticket.report(receipt(), Decimal('1.44'))
    assert marks == ([3, 4, 8, 9, 10, 11] if fault == 'expired' else [3, 4])
