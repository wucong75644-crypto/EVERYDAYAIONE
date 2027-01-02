"""Synthetic fallback usage snapshots through the website meter."""
from types import SimpleNamespace

import pytest

from services.adapters.types import StreamChunk
from services.website_chat_cost import MeteredUsage, TurnMeter, net_micros


def frame(attempt='fallback', provider='dashscope', *, tokens=False, charge=None):
    context = SimpleNamespace(provider=provider, attempt_id=attempt,
                              model_id='qwen3.8-flash' if provider == 'dashscope' else 'claude-haiku-5-5')
    # 43,750 ordinary inputs cost 35,000,000 nano-CNY, exactly one point.
    fields = dict(prompt_tokens=43750, prompt_tokens_details={'cached_tokens': 0}) if tokens else {}
    return StreamChunk(attempt_context=context, credits_consumed=charge, **fields)


@pytest.mark.parametrize('charge', [0, 1.25])
@pytest.mark.parametrize('order', ['combined', 'late', 'early'])
def test_credit_receipt_wins_even_when_tokens_arrive_separately(order, charge):
    usage, meter = MeteredUsage(), TurnMeter()
    if order == 'late':
        meter.observe(usage, frame(tokens=True))
        assert net_micros(usage) == 1_000_000
    for _ in range(2):
        meter.observe(usage, frame(tokens=order == 'combined', charge=charge))
    meter.observe(usage, frame(tokens=True))
    assert usage['prompt_tokens'] == 43750
    assert usage['api_credits'] == charge
    assert usage.nano == 0
    assert net_micros(usage) == charge * 1_000_000


def test_mixed_receipts_replace_only_own_estimate():
    usage = MeteredUsage()
    TurnMeter().observe(usage, frame('normal', tokens=True))
    TurnMeter().observe(usage, frame('kie', 'kie', charge=0.24))
    meter = TurnMeter()
    meter.observe(usage, frame(tokens=True))
    assert net_micros(usage) == 2_240_000
    for amount in (0.3, 1.25, 1.25):
        meter.observe(usage, frame(charge=amount))
    assert usage['api_credits'] == 1.49
    assert usage['prompt_tokens'] == 87500
    assert net_micros(usage) == 2_490_000
