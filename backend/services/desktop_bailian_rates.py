"""Beijing online inference, nano-CNY per token. One point = 0.035 CNY.

Desktop and website online routes, no Batch, session or 1h writes.
Check account discounts against the supplier bill before rollout.
"""
from typing import NamedTuple

from services.model_cache_usage import token_count

POINT_UNITS = 35_000_000


class Rate(NamedTuple):
    ordinary: int
    read: int
    create: int | None
    output: int


# Beijing public price per million tokens multiplied by 1,000.
# Kimi implicit reads are 0.8 CNY/M, NOT its explicit-cache rate of 0.4.
RATES = {
    'qwen4-35b-a3b': Rate(400, 20, 500, 2400),
    'qwen4-max': Rate(10000, 500, 12500, 30000),
    'deepseek-v4-pro': Rate(12000, 1000, None, 24000),
    'kimi-k2.5': Rate(4000, 800, None, 21000),
}


WEBSITE_RATES = {
    **RATES,
    'qwen3.8-flash': Rate(800, 100, 1250, 2700),
    'kimi-k3': Rate(20000, 2000, 20000, 100000),
}


def reserve_points(model_id: str, prompt: int, output: int) -> int | None:
    rate = RATES.get(model_id)
    if rate is None or token_count(prompt) is None or token_count(output) is None:
        return None
    ceiling = prompt * max(rate.ordinary, rate.create or 0) + output * rate.output
    return (ceiling + POINT_UNITS - 1) // POINT_UNITS


def cost_units(model_id: str, usage: dict) -> int | None:
    """Price totals once. Absorb unverified input rather than billing it as a miss."""
    rate = WEBSITE_RATES.get(model_id)
    if rate is None or not isinstance(usage, dict):
        return None
    prompt = token_count(usage.get('prompt_tokens'))
    output = token_count(usage.get('completion_tokens'))
    if prompt is None or output is None:
        return None
    read = token_count(usage.get('cached_tokens'))
    write = token_count(usage.get('cache_creation_input_tokens', 0))
    if (write is None
            or (read is None and 'cached_tokens' in usage)
            or (read or 0) + write > prompt):
        return None
    # An unpriced write is excluded from ordinary input and absorbed by the company.
    ordinary = 0 if read is None else prompt - read - write
    return (ordinary * rate.ordinary + (read or 0) * rate.read
            + write * (rate.create or 0) + output * rate.output)


def fully_priced(model_id: str, usage: dict) -> bool:
    rate = RATES.get(model_id)
    return bool(rate and 'cached_tokens' in usage
                and (rate.create is not None or not usage.get('cache_creation_input_tokens'))
                and cost_units(model_id, usage) is not None)
