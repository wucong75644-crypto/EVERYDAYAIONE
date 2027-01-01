"""Safe cache telemetry for one supplier receipt, separate from employee billing."""
import json
from decimal import Decimal

from loguru import logger


def token_count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def public_details(receipt) -> dict:
    """Never pass arbitrary provider fields to logs, clients or ledger."""
    result = {}
    for name, keys in (("prompt_tokens_details", ("cached_tokens", "cache_creation_input_tokens")),
                       ("completion_tokens_details", ("reasoning_tokens",))):
        source = getattr(receipt, name, None)
        if isinstance(source, dict):
            fields = {key: source[key] for key in keys if token_count(source.get(key)) is not None}
            total = token_count(getattr(receipt, name.removesuffix("_details"), None))
            if fields and total is not None and sum(fields.values()) <= total:
                result[name] = fields
    return result


def record_usage(model: str, protocol: str, receipt, *, desktop: bool, kie_credits=None, cache_decision=None):
    """Count zero-hit receipts. Unknown fields stay null, never implicitly zero."""
    try:
        _emit(model, protocol, receipt, desktop, kie_credits, cache_decision)
    except Exception:
        # A diagnostic failure must not change settlement or retry a paid call.
        return


def _emit(model, protocol, receipt, desktop, kie_credits, cache_decision):
    from config.model_aliases import canonical_model_id
    from services.adapters.factory import get_model_config
    from services import model_gateway

    context = model_gateway.get_model_attempt_context()
    kind = "unattributed"
    if desktop:
        kind = "desktop_chat"
    elif context and canonical_model_id(context.model_id) == model:
        kind = "task" if context.task_id else "gateway"
        if context.turn_index is not None:
            kind = "tool_loop"
        usage_kind = getattr(context, "usage_kind", None)
        if isinstance(usage_kind, str) and usage_kind in model_gateway.USAGE_KINDS:
            kind = usage_kind
    prompt = token_count(receipt.prompt_tokens)
    output = token_count(receipt.completion_tokens)
    details = public_details(receipt)
    inputs = details.get("prompt_tokens_details", {})
    read = inputs.get("cached_tokens")
    write = inputs.get("cache_creation_input_tokens")
    normal = None
    if None not in (prompt, read, write) and read + write <= prompt:
        normal = prompt - read - write
    credit = str(kie_credits) if isinstance(kie_credits, Decimal) and kie_credits.is_finite() else None
    # KIE models are selected exclusively from its static desktop registry.
    if protocol.startswith("dashscope.") and get_model_config(model) is None:
        model = "unregistered"
    row = dict(provider=protocol.partition(".")[0], model=model, protocol=protocol,
               source="desktop" if desktop else "server", task_kind=kind,
               prompt_tokens=prompt, completion_tokens=output, cached_tokens=read,
               cache_creation_input_tokens=write, uncached_tokens=normal,
               reasoning_tokens=details.get("completion_tokens_details", {}).get("reasoning_tokens"),
               kie_credits=credit)
    if kind == "website_chat" and protocol.startswith("dashscope."):
        from services.agent.observability.website_wire import current
        trace = current.get()
        if trace and trace.get("summary"):
            row["website_wire"] = dict(trace["summary"], request_index=context.request_index,
                                       turn_index=token_count(context.turn_index), attempt=trace["attempt"])
    if cache_decision is not None and desktop and protocol.startswith("kie."):
        try:
            row["cache_decision"] = cache_decision(read, write)
        except Exception:
            pass  # Always preserve the original aggregate counters.
    logger.info("LLM_CACHE_USAGE {}", json.dumps(row, separators=(",", ":")))
