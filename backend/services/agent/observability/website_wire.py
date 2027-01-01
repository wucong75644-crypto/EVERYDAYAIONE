"""Per-gateway, bounded comparisons of actual DashScope inputs. No prompt storage."""
from contextvars import ContextVar
import hashlib
import json
import secrets

# Only the current session's last accepted request and one pending send.
# The diagnostic limit never constrains the actual request or model context.
_LIMIT = 512
current = ContextVar("gateway_wire_comparison", default=None)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode()


def _parts(item):
    content = item.get("content", item.get("output"))
    return content if isinstance(content, list) else [content]


def _media(item):
    return any(isinstance(p, dict) and p.get("type") in {
        "image_url", "input_image", "video_url", "input_video", "input_audio"}
        for p in _parts(item))


def _category(item):
    if _media(item):
        return "media"
    if item.get("type") in {"function_call", "function_call_output"} or item.get("tool_calls"):
        return "tool"
    role = item.get("role")
    if role in ("system", "developer"):
        for part in _parts(item):
            text = part.get("text") if isinstance(part, dict) else part
            if isinstance(text, str):
                if text.startswith("<turn>") and "<current_time>" in text:
                    return "time"
                if text.startswith("<context>"):
                    return "session"
        return "system"
    return role if role in ("assistant", "user", "tool") else "other"


def measure(messages, body, protocol):
    """Reuse the wire byte count pass. Key order and tool choice matter."""
    trace = current.get() if protocol.startswith("dashscope.") else None
    sizes, marks = [], []
    for item in messages:
        raw = _encode(item)
        sizes.append(len(raw))
        if trace is not None and len(marks) < _LIMIT:
            marks.append(hashlib.sha256(raw).digest())
        del raw
    if trace is None:
        return sizes
    if "trace" not in trace:
        # Independent of user, task, request, prompt and provider identifiers.
        trace["trace"] = secrets.token_hex(16)
    model = hashlib.sha256(_encode([body.get("model"), protocol])).digest()
    tools = hashlib.sha256(_encode([body.get("tools"), body.get("tool_choice")])).digest()
    old = trace.get("previous")
    stable, reason, changed = 0, "initial", None
    if old and model != old[0]:
        reason = "model_or_protocol"
    elif old:
        _, prior_tools, prior, total = old
        changed = tools != prior_tools
        while stable < min(len(prior), len(marks)) and prior[stable] == marks[stable]:
            stable += 1
        if changed:
            reason = "tools"
        elif stable == _LIMIT and min(total, len(messages)) > _LIMIT:
            reason = "limit"
        elif stable < min(total, len(messages)):
            reason = _category(messages[stable])
        elif total == len(messages):
            reason = "unchanged"
        else:
            reason = "append" if len(messages) > total else "shorter"
    trace["pending"] = (model, tools, marks, len(messages))
    trace["summary"] = dict(trace=trace["trace"], messages=len(messages),
                            stable_messages=stable, first_change=reason,
                            tools_changed=changed,
                            first_media_index=next((i for i, m in enumerate(messages) if _media(m)), None))
    return sizes


def accepted():
    trace = current.get()
    if trace is not None and "pending" in trace:
        trace["previous"] = trace.pop("pending")
