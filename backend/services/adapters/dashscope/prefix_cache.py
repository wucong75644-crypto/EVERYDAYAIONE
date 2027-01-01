"""Only mark an approved stable system boundary, never the current question."""
import json
import re

from services.cache_modes import allow_paid_write
from services.model_cache_policy import Ticket, beneficial, reserve

_DYNAMIC = re.compile(r'https?://|data:|;base64|[a-z0-9+/]{256}|\d{4}-\d\d-\d\d[T ]\d\d:|[0-9a-f]{8}-[0-9a-f-]{27}', re.I)


async def admit_prefix(body, original, enabled):
    from services.model_gateway import get_model_attempt_context
    if not enabled or body['model'] != 'qwen3.8-flash' or not original:
        return Ticket()
    if not allow_paid_write('dashscope', body['model']):
        return Ticket()
    # Flash fen per million, first input included in the write.
    if not beneficial(80, 125, 10, 1):
        return Ticket()
    ctx = get_model_attempt_context()
    if not ctx or ctx.model_id != body['model'] or not ctx.cache_scope or not all(ctx.cache_scope):
        return Ticket()
    if original[0].get('role') != 'system' or not body['messages']:
        return Ticket()
    parts = original[0].get('content')
    wire = body['messages'][0].get('content')
    if (not isinstance(parts, list) or not parts or not isinstance(wire, list)
            or len(wire) != len(parts) or parts[-1].get('cache_control') != {'type': 'ephemeral'}
            or any(p.get('type') != 'text' for p in wire)):
        return Ticket()
    # Only the first plain-text block may be common. Session preferences,
    # memory and everything after it remain outside the public boundary.
    if (len(ctx.cache_scope) == 3 and set(wire[0]) == {"type", "text"}
            and set(body["messages"][0]) == {"role", "content"}
            and body["messages"][0]["role"] == "system"
            and isinstance(wire[0]["text"], str) and len(wire[0]["text"]) >= 1024):
        from services.enterprise_cache import approved_scope, reserve_public
        org, user, _ = ctx.cache_scope
        scope = approved_scope(org, body["model"], "dashscope.chat_completions",
                               wire[0]["text"], body.get("tools"), body.get("tool_choice"))
        if scope:
            ticket = await reserve_public(scope, user, ctx.request_id)
            if ticket.enabled:
                wire[0]["cache_control"] = {"type": "ephemeral"}
            return ticket
    # Hash exactly the prefix the provider sees, including the offered tools.
    prefix = json.dumps([body.get('tools'), wire], ensure_ascii=False)
    if len(prefix) < 1024 or _DYNAMIC.search(prefix):
        return Ticket()
    scope = ('dashscope.chat_completions', body['model'], *ctx.cache_scope)
    ticket = await reserve(scope, prefix, observation_id=ctx.request_id, observe_usage=True)
    if ticket.enabled:
        wire[-1]['cache_control'] = {'type': 'ephemeral'}
    return ticket
