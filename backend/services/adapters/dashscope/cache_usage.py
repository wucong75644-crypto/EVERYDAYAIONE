"""Presence-aware Bailian usage metadata. Totals already include cached tokens."""

from services.model_cache_usage import token_count


def _details(usage, key):
    value = usage.get(key)
    return value if isinstance(value, dict) else {}


def cache_details(usage: dict, *, responses: bool) -> dict[str, int]:
    result = {}
    for field in ("cached_tokens", "cache_creation_input_tokens"):
        primary = "input_tokens_details" if responses else "prompt_tokens_details"
        secondary = "prompt_tokens_details" if responses else "input_tokens_details"
        for source in (_details(usage, primary), _details(usage, secondary), usage):
            alias = "prompt_cache_hit_tokens" if field == "cached_tokens" else "cache_write_tokens"
            count = token_count(source.get(field, source.get(alias)))
            if count is not None:
                result[field] = count
                break
    # Responses may report writes only on billing steps. A top-level total,
    # including a reported zero, is authoritative and must never be added twice.
    steps = usage.get("x_details")
    write = "cache_creation_input_tokens"
    if responses and write not in result and isinstance(steps, list):
        writes = [token_count(_details(step, "prompt_tokens_details").get(write))
                  for step in steps if isinstance(step, dict)]
        known = [count for count in writes if count is not None]
        if known and len(known) == len(steps) and token_count(sum(known)) is not None:
            result[write] = sum(known)
    total = token_count(usage.get("input_tokens" if responses else "prompt_tokens"))
    if total is not None and result.get("cached_tokens", 0) > total:
        result.pop("cached_tokens", None)
    return result


def reasoning_details(usage: dict, *, responses: bool) -> dict[str, int]:
    key = "output_tokens_details" if responses else "completion_tokens_details"
    count = token_count(_details(usage, key).get("reasoning_tokens"))
    return {} if count is None else {"reasoning_tokens": count}
