"""Coordinate paid prefix admission, never serving or storing prompts or answers."""
import hashlib
import json
import re

from services.model_cache_policy import Ticket, reserve

_VERSION = 'enterprise-public-v1'
_MODELS = {'dashscope.chat_completions': {'qwen3.8-flash'},
           'kie.messages': {'claude-haiku-5-5', 'claude-sonnet-5-6'}}
_TRANSIENT = re.compile(r'data:[a-z0-9.+/-]{1,100};base64,|https?://|x-oss-signature|x-amz-signature|'
                        r'bearer\s+[a-z0-9._-]+|\d{4}-\d\d-\d\d[T ]\d\d:|'
                        r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', re.I)


def _hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def approval_digest(org, model, protocol, text, tools=None, tool_choice=None):
    """Review exactly the serialized prefix including schema key and tool ordering."""
    if (not isinstance(org, str) or not org.strip() or model not in _MODELS.get(protocol, ())
            or not isinstance(text, str) or not text.strip() or len(text) > 256000
            or (tools is not None and not isinstance(tools, list))):
        raise ValueError('Invalid public prefix')
    data = json.dumps([_VERSION, _hash(org), model, protocol, text, tools, tool_choice],
                      ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    scan = data
    if protocol == 'kie.messages':
        from services.desktop_kie_prefix import _rejection, _declaration_rejection
        scanned = []
        if _rejection(text, system=True) or _declaration_rejection(tools, tool_choice, {}, scanned):
            raise ValueError('Unsafe Claude public prefix')
        # Only the exact approved static references accepted by the system
        # scanner are allowed. The review digest still covers original bytes.
        scan = json.dumps([text.replace('https://', ''), scanned, tool_choice], ensure_ascii=False)
    if len(data) > 256000 or _TRANSIENT.search(scan):
        raise ValueError('Public prefix must be stable and bounded')
    return _hash(data)


def approved_scope(org, model, protocol, text, tools, tool_choice):
    from core.config import get_settings
    settings = get_settings()
    if not settings.enterprise_cache_enabled or not org:
        return None
    try:
        org = str(org)
        digest = approval_digest(org, model, protocol, text, tools, tool_choice)
        if protocol == 'dashscope.chat_completions' and tools is None and tool_choice is None:
            from services.prompt_builder.layers.static_layer import StaticLayer
            if text == StaticLayer.render():
                return (_VERSION, protocol, model, digest)
        if digest in (v.strip() for v in settings.enterprise_cache_approvals.split(',')):
            return (_VERSION, protocol, model, digest)
    except (TypeError, ValueError, RecursionError, OSError):
        pass
    return None


async def reserve_public(scope, user_id, observation_id):
    if not scope or scope[0] != _VERSION or not user_id or not observation_id:
        return Ticket()
    # Employee identifiers never become part of shared Redis keys. A scoped
    # witness expires or is removed once two distinct employees have receipts.
    witness = _hash(json.dumps([scope, str(user_id)]))
    request = _hash(json.dumps([witness, str(observation_id)]))
    return await reserve(scope, scope[-1], observation_id=request,
                         observe_usage=True, observer=witness)
