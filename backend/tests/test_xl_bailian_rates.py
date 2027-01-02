"""Anonymized aggregate usage, never replay original requests."""
import pytest
from services.desktop_bailian_rates import cost_units, reserve_points, POINT_UNITS


def test_772_aggregate():
    cost = cost_units('qwen4-35b-a3b', dict(prompt_tokens=182168918, cached_tokens=181515776,
                                          completion_tokens=37031))
    assert cost == 3_980_446_720
    assert divmod(cost, POINT_UNITS) == (113, 25_446_720)


@pytest.mark.parametrize('model,ordinary,hit,out', [
    ('qwen4-35b-a3b', 400, 20, 2400), ('qwen4-max', 10000, 500, 30000),
    ('kimi-k2.5', 4000, 800, 21000), ('deepseek-v4-pro', 12000, 1000, 24000)])
def test_known_zero_unknown_and_hits(model, ordinary, hit, out):
    usage = dict(prompt_tokens=100, completion_tokens=10, reasoning_tokens=9)
    assert cost_units(model, usage) == out * 10
    for n in (0, 10, 100):
        cost = cost_units(model, dict(usage, cached_tokens=n))
        assert cost == (100 - n)*ordinary + n*hit + 10*out
        assert cost <= reserve_points(model, 100, 10) * POINT_UNITS
    for bad in (True, -1, 3.5, 101, '1'):
        assert cost_units(model, dict(usage, cached_tokens=bad)) is None
    assert cost_units(model, dict(usage, cached_tokens=99, cache_creation_input_tokens=2)) is None
