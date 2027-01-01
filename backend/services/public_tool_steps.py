"""Presentation copies only. Do not write these back to tool or model state."""

from schemas.tool_facts import BusinessFacts


def _key(block):
    if isinstance(block, dict) and block.get("type") == "tool_step":
        pair = block.get("tool_name"), block.get("tool_call_id")
        if all(isinstance(v, str) and v for v in pair):
            return pair
    return None


def _restricted(block):
    facts = block.get("business_facts")
    return (isinstance(facts, dict) and facts.get("restricted")
            or "_workspace_sources" in block or "_workspace_requires_boundary" in block)


def is_argument_rejection(block):
    facts = block.get('business_facts')
    return (isinstance(facts, dict) and not _restricted(block) and block.get('status') == 'error'
            and block.get('error_category') == 'arguments' and block.get('execution_status') == 'not_started'
            and facts.get('business_status') == facts.get('dispatch') == 'not_started'
            and facts.get('submission_state') == 'not_dispatched')


def can_resolve(block, *, arguments=False):
    facts = block.get('business_facts') or {}
    if (not isinstance(facts, dict) or _restricted(block) or block.get('status') != 'completed'
            or block.get('execution_status') not in (None, 'accepted')
            or facts.get('dispatch') != 'started' or facts.get('coverage') == 'partial'
            or facts.get('truncated') or facts.get('has_more')):
        return False
    status, stage = facts.get('business_status'), facts.get('submission_state')
    if arguments:
        # Validation succeeded and the handler returned success. This does not
        # certify that the returned data covers the user's entire request.
        return (status == 'success' and stage in (None, 'completed')
                and block.get('execution_status') is None and facts.get('coverage') in ('complete', 'unknown'))
    return ((status == 'waiting' and stage in ('accepted', 'submitted'))
            or (status == 'success' and stage in (None, 'completed') and facts.get('coverage') == 'complete'))


def public_step(block, denied=()):
    if not isinstance(block, dict):
        return block
    if block.get("type") in ("image", "video") and block.get("failed") and block.get("error"):
        return {**block, "error": "生成失败"}
    if block.get("type") != "tool_step":
        return block
    base = {k: block[k] for k in ("type", "tool_name", "tool_call_id", "status",
                                   "execution_status", "presentation") if k in block}
    if _restricted(block) or _key(block) in denied:
        from services.tools.business_facts import restricted_facts
        base["business_facts"] = restricted_facts()
        return base
    facts = block.get("business_facts")
    facts = facts if isinstance(facts, dict) else {}
    if facts:
        base["business_facts"] = {k: v for k, v in facts.items() if k in BusinessFacts.model_fields}
    category = block.get("error_category")
    if block.get("status") == "error" and isinstance(category, str):
        from services.tools.feedback import FEEDBACK
        if any(category == item[0] for item in FEEDBACK.values()):
            base["error_category"] = category
    links = block.get("resolves_tool_call_ids")
    kind = block.get("resolution_kind")
    if (isinstance(links, list) and 0 < len(links) <= 100
            and (kind is None or kind == 'arguments' and len(links) == 1)
            and can_resolve(block, arguments=kind == 'arguments')
            and all(isinstance(key, str) and 0 < len(key) <= 300 and key != block.get("tool_call_id")
                    and (block.get("tool_name"), key) not in denied for key in links)
            and len(set(links)) == len(links)):
        base["resolves_tool_call_ids"] = list(links)
        if kind:
            base["resolution_kind"] = kind
    if "elapsed_ms" in block:
        base["elapsed_ms"] = block["elapsed_ms"]
    if (block.get("execution_status") in ("not_started", "confirmation_required", "cancelled")
            or facts.get("dispatch") == "not_started"
            or facts.get("business_status") in ("not_started", "cancelled")
            or facts.get("submission_state") in ("confirmation_required", "not_dispatched",
                                                "not_started", "not_submitted")):
        return base
    # A dispatched failure may contain raw provider diagnostics even in its
    # display summary. The structured receipt is the only public error source.
    business = facts.get("business_status")
    if business in ("error", "timeout") or facts.get("submission_state") == "failed":
        if (block.get("status") in ("completed", "error")
                and facts.get("dispatch") in ("started", "cached", "replayed")):
            base["output"] = "工具执行超时" if business == "timeout" else "工具执行失败"
    elif block.get("status") == "completed":
        for key in ("input", "code", "output", "emitted_kinds", "result_files"):
            if key in block:
                base[key] = block[key]
    return base


def _denied(parts):
    return {key for part in parts if (key := _key(part)) and _restricted(part)}


def public_blocks(parts):
    if not isinstance(parts, list):
        return parts
    denied = _denied(parts)
    return [public_step(part, denied) for part in parts]


def public_message(message):
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        return {**message, "content": public_blocks(message["content"])}
    return message


def public_delivery(payload):
    """Snapshot and incremental events are two views of the same delivery attempt."""
    out = dict(payload)
    if "message" in out:
        out["message"] = public_message(out["message"])
    for key in ("block", "content_part"):
        if key in out:
            out[key] = public_step(out[key])
    if "accumulated_blocks" not in out and "events" not in out:
        return out
    parts = out.get("accumulated_blocks") or []
    events = out.get("events") or []
    updates = [(e["payload"] if isinstance(e, dict) and isinstance(e.get("payload"), dict) else {})
               for e in events]
    denied = _denied(parts) | _denied(update.get("block") for update in updates)
    if parts:
        out["accumulated_blocks"] = [public_step(part, denied) for part in parts]
    if events:
        out["events"] = [
            {**event, "payload": {**update, "block": public_step(update["block"], denied)}}
            if "block" in update else event for event, update in zip(events, updates)
        ]
    return out
