"""Desktop Claude static policies and conditional personal history caching."""
import hashlib
import json
import re
from dataclasses import dataclass, field

from services import enterprise_cache, desktop_kie_rolling as rolling
from services.cache_modes import allow_paid_write
from services.desktop_kie_messages import claude_payload
from services.desktop_kie_models import KIE_CHATS
from services.model_cache_policy import beneficial, reserve

_BRANCH = re.compile(r'[a-zA-Z0-9_-]{16,128}')
_DYNAMIC = re.compile(
    r'https?://|data:|base64|x-amz-|x-oss-|request[_ -]?id|timestamp|'
    r'\d{4}-\d\d-\d\d|\d\d:\d\d:\d\d|\b\d{10,13}\b|'
    r'[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}|'
    r'(?<![a-z0-9+/])[a-z0-9+/]{256}', re.I | re.ASCII,
)


def _prefix(args, diagnostic=None):
    # Use wire order, including tool schemas, without copying user/media history.
    system = []
    for message in args['messages']:
        if message['role'] != 'system':
            break
        system.append(message['content'])
    length = sum(map(len, system))
    if length < 8192:
        if diagnostic is not None:
            diagnostic.update(reason='insufficient_prefix')
        return None
    # Bound the extra inspection work, not the model's input length.
    if length > 256_000:
        return None
    data = json.dumps([system, args.get('tools'), args.get('tool_choice')],
                      ensure_ascii=False, separators=(',', ':'))
    if len(data) > 256_000 or _DYNAMIC.search(data):
        return None
    return hashlib.sha256(data.encode()).hexdigest()


# Preserve every character and the original role. Only cut at the start of
# an existing OpenClaw section, never inside a value, URL or JSON payload.
_SECTION = re.compile(r'^## (?:Workspace|Project Context|Runtime|Current Date & Time|User Identity|'
                      r'User Time Zone|Workspace Files)(?:[ \t]*\r?$|[ \t]+\()', re.M)


def _section_wire(payload):
    blocks = payload.get('system')
    if not blocks or set(blocks[0]) != {'type', 'text'} or blocks[0]['type'] != 'text':
        return payload
    text = blocks[0]['text']
    match = _SECTION.search(text) if isinstance(text, str) else None
    if not match or not text[:match.start()].strip():
        return payload
    left = dict(type='text', text=text[:match.start()])
    right = dict(type='text', text=text[match.start():])
    return dict(payload, system=[left, right, *blocks[1:]])


def _approved(org, payload):
    blocks = payload.get('system')
    if not blocks or set(blocks[0]) != {'type', 'text'} or blocks[0]['type'] != 'text':
        return None
    text = blocks[0]['text']
    from services.desktop_kie_prefix import snapshot
    points = snapshot({k: payload[k] for k in ('model', 'tools', 'tool_choice') if k in payload}
                      | {'system': [blocks[0]]})
    if not points or points[0].length < 8192:
        return None
    return enterprise_cache.approved_scope(
        org, payload['model'], 'kie.messages', text, payload.get('tools'), payload.get('tool_choice'))


def _public_scope(org, model, args):
    first = args['messages'][0]
    if first['role'] != 'system' or (len(first['content']) < 8192 and not args.get('tools')):
        return None
    # Reuse the wire converter without reading any private suffix or decoding media.
    # This local projection never enters the model request.
    projection = dict(messages=[first, dict(role='user', content='.')], max_tokens=1)
    for key in ('tools', 'tool_choice'):
        if args.get(key) is not None:
            projection[key] = args[key]
    return _approved(org, _section_wire(claude_payload(model, projection, stream=False)))


@dataclass(frozen=True)
class CachePlan:
    prefix: str = field(repr=False)
    ticket: object = field(repr=False)
    public_scope: tuple | None = field(default=None, repr=False)
    org: str = field(default="", repr=False)

    def __bool__(self):
        return self.ticket.enabled

    def mark(self, payload, args):
        # Full context and tool declarations remain intact. Mark one boundary only.
        if not allow_paid_write('kie', payload.get('model')):
            return False
        if isinstance(self.ticket, rolling.RollingTicket):
            projected = _section_wire(payload)
            if not self.ticket.verify(projected):
                return False
            if self and projected is not payload:
                payload['system'] = projected['system']
            return True
        if self.public_scope is not None:
            projected = _section_wire(payload)
            if _approved(self.org, projected) != self.public_scope:
                return False
            if self and projected is not payload:
                payload['system'] = projected['system']
            boundary = 0
        else:
            if self.prefix != _prefix(args):
                return False
            boundary = -1
        if self:
            payload['system'][boundary]['cache_control'] = {'type': 'ephemeral'}
        return True


async def plan_cache(model, args, actor, branch, observation_id, *, diagnostic=None, validated_wire=None):
    # Only fixed decisions leave this function, never identifiers or prefix data.
    if diagnostic is None:
        diagnostic = {}
    diagnostic.update(scope='none', reason='disabled')
    if (not allow_paid_write('kie', model) or not actor.org_id
            or not actor.user_id or not observation_id):
        return None
    if branch is not None and (not isinstance(branch, str) or not _BRANCH.fullmatch(branch)):
        diagnostic.update(reason="invalid_branch")
        return None
    spec = KIE_CHATS[model]
    # Compare against the observed ordinary Messages baseline for one future reuse.
    if not beneficial(spec.input_rate, spec.explicit_write_rate, spec.explicit_read_rate, 1):
        diagnostic.update(reason="not_economical")
        return None
    org = str(actor.org_id)
    public = _public_scope(org, model, args)
    if public is not None and not (branch and rolling.enabled(model)):
        # Observation, suspension or contention must never turn into a private write.
        ticket = await enterprise_cache.reserve_public(public, actor.user_id, observation_id)
        diagnostic.update(scope='public', reason=getattr(ticket, 'reason', 'unavailable'))
        return CachePlan('', ticket, public, org)
    # A legacy caller has no stable identity for private history.
    first = args['messages'][0]
    short = first['role'] != 'system' or len(first['content']) < 8192
    diagnostic.update(public_reason='personal_priority' if public else (
        'insufficient_prefix' if short else 'unapproved_prefix'))
    if branch is None:
        diagnostic.update(reason='missing_branch')
        return None
    scope = ('desktop', org, str(actor.user_id), branch, model, 'kie.messages')
    if rolling.enabled(model):
        from services.desktop_kie_messages import build_payload
        # Observe the same wire shape used by the provider, after media resolution.
        payload = validated_wire if validated_wire is not None else build_payload(model, args)
        projected = _section_wire(payload)
        ticket = await rolling.acquire(scope, model, projected, observation_id, diagnostic,
                                       sectioned=projected is not payload)
        return CachePlan('', ticket) if ticket is not None else None
    diagnostic.update(scope='personal', reason='unstable_or_oversized')
    prefix = _prefix(args, diagnostic)
    if prefix is None:
        return None
    ticket = await reserve(scope, prefix, observation_id=observation_id, observe_usage=True)
    diagnostic.update(reason=getattr(ticket, 'reason', 'unavailable'))
    return CachePlan(prefix, ticket)
