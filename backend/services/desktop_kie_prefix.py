"""Ordered, request-local Claude prefix fingerprints. Never store wire content."""
import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Point:
    digest: str
    length: int
    kind: str
    message: int
    block: int


# Only the exact documentation host and ordinary static paths are eligible.
# Never treat an approved URL as permission for another URL in the same block.
_DOC = re.compile(
    r'(?<![\w:/@.-])https://docs\.openclaw\.ai'
    r'(?:/[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*)*/?'
    r'(?=$|[\s"\'\x60)\]>，。；、）】])'
)
# These are literal references in OpenClaw's system text. Only mask the
# scheme in the scanner copy. The original text still feeds hashing and KIE.
_SYSTEM_REFERENCE = re.compile(
    r"""(?:^|(?<=[\s("'‘“<\x60\[]))https://(?:github\.com/openclaw/openclaw|community\.openclaw\.ai/)"""
    r"""(?=$|[\s"'\x60)\]>，。；、）】])"""
)
_VOLATILE = re.compile(
    r'\d{4}-\d\d-\d\d|\d\d:\d\d:\d\d|\b\d{10,13}\b|'
    r'[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}', re.ASCII,
)
_CREDENTIAL = re.compile(r'(?:api[_-]?key|(?:access|refresh|session|id|auth)[_-]?token|client[_-]?secret|secret[_-]?key|authorization|cookie|signature|password|token|private[_-]?key)["\x27]?\s*[:=]', re.I | re.ASCII)
_OPAQUE = re.compile(r'(?<![a-z0-9+/])[a-z0-9+/]{256}')
_ID = re.compile(r'[A-Za-z0-9_-]{1,256}')
_URL_SIGNALS = ('http:', 'https:', '://')
_SENSITIVE = ('data:', 'base64', 'x-amz-', 'x-oss-', 'bearer ', 'bearer\t')


def _rejection(text, system=False):
    if system and 'https://' in text:
        text = _SYSTEM_REFERENCE.sub(lambda m: m[0][len('https://'):], text)
    if 'https://docs.openclaw.ai' in text:
        # Preserve dynamic-token checks on the path itself.
        text = _DOC.sub(lambda m: m[0][len('https://'):], text)
    if (':' in text or '=' in text) and _CREDENTIAL.search(text):
        return 'sensitive_content'
    # Bound the temporary Unicode lowercase buffer. All other checks have a
    # finite width; overlap enough to detect a token spanning two slices.
    for start in range(0, len(text), 65536):
        folded = text[start:start + 65536 + 256].lower()
        if any(signal in folded for signal in _URL_SIGNALS):
            return 'unapproved_url'
        if any(signal in folded for signal in ('request_id', 'request-id', 'request id',
                                                'requestid', 'timestamp')) or _VOLATILE.search(folded):
            return 'volatile_content'
        if any(signal in folded for signal in _SENSITIVE) or _OPAQUE.search(folded):
            return 'sensitive_content'
    return None


def _wire(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


# Match complete credential field names, not arbitrary names ending in
# 'token'. This exception is only for a valueless string declaration.
_FIELD_NAMES = {'token', 'cookie', 'Cookie', 'password', 'base64', 'gatewayToken', 'pageToken',
                'Authorization', 'authorization', 'signature'}
_FIELD_PATTERN = re.compile(
    r'(?:api[_-]?key|(?:access|refresh|session|id|auth)[_-]?token|client[_-]?secret|'
    r'(?:secret|private)[_-]?key)', re.ASCII | re.I,
)
# Shipped descriptions are protocol metadata only at these root paths.
# A different value, a default, or an example must still go through the scanner.
_DECLARATIONS = {
    ('plugins', 'reviewToken'): 'Capability review acknowledged by the operator.',
    ('dir_list', 'pageToken'): 'Pagination token from a previous dir_list call. Omit to start from the beginning.',
    ('file_write', 'contentBase64'): 'Base64-encoded bytes to write. Maximum 16 MB after decode.',
    ('pdf', 'password'): 'Password for encrypted PDFs.',
}
# OpenClaw 2026.12.27, exact shipped help only. Never skip a whole schema.
_HELP_DIGESTS = {
    ('dashboard', 'props'): '4084efd33eef7b5ad4204b67af20822f9acb535e8547aae07c013962a3c64b1a',
    ('sessions', 'icon'): '2850d887b90f0ce077a4bc0fe7feac54cf34c26885140bc556d51996882176ef',
    ('show_widget', 'report'): '8b6690f578014b27f98cc42aabbf9b290632968c80eef4bdd6023f28d72cae33',
    ('show_widget', None): '2316b7d4c50c3327384432552060a34471fef8dba4c4b1461e33118073a34980',
    ('portal', None): '09e8faecec8dad524129fdfaeb8650ba58a726afbb3215883f0f3e292b340c71',
}


def _verified_help(tool, field, text):
    expected = _HELP_DIGESTS.get((tool, field))
    return expected and isinstance(text, str) and hashlib.sha256(text.encode()).hexdigest() == expected


_MESSAGE_DESCRIPTIONS = {
    'media': 'Media URL/path. data: use buffer.',
    'buffer': 'Base64 attachment payload; data URL ok.',
}
_SCHEMA_MAPS = {'$defs', 'definitions', 'dependentSchemas', 'patternProperties'}
_SCHEMA_LISTS = {'allOf', 'anyOf', 'oneOf', 'prefixItems'}
_SCHEMA_CHILDREN = {'items', 'additionalProperties', 'contains', 'not', 'if', 'then', 'else',
                    'propertyNames', 'unevaluatedProperties', 'unevaluatedItems'}


def _plain_string(node):
    # Restrict exceptions to metadata-only declarations. Defaults, examples,
    # constants, enums, nested constraints and extensions cannot pass here.
    return (isinstance(node, dict) and node.get('type') == 'string'
            and set(node) <= {'type', 'description'}
            and isinstance(node.get('description', ''), str))


def _attachment_scan(node):
    # Only sessions_spawn.attachments or skill_library.files item encoding
    # in the inspected OpenClaw shape; never remove an actual attachment value.
    if not isinstance(node, dict) or node.get('type') != 'array':
        return node
    items = node.get('items')
    if not isinstance(items, dict) or items.get('type') != 'object':
        return node
    props = items.get('properties')
    encoding = {'type': 'string', 'enum': ['utf8', 'base64']}
    literals = {'anyOf': [{'type': 'string', 'const': v} for v in ('utf8', 'base64')]}
    if not isinstance(props, dict) or props.get('encoding') not in (encoding, literals):
        return node
    return dict(node, items=dict(items, properties=dict(props, encoding={'type': 'string'})))


def _scan_schema(node, *, tool_name=None, depth=0):
    """Copy only recognized schema paths. Preserve arbitrary values verbatim."""
    if not isinstance(node, dict) or depth >= 32:
        return node

    def child(value):
        return _scan_schema(value, depth=depth + 1)

    scan = dict(node)
    for key, value in node.items():
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            scan[key] = {name: child(schema) for name, schema in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            scan[key] = [child(schema) for schema in value]
        elif key in _SCHEMA_CHILDREN:
            scan[key] = child(value)
    props = node.get('properties')
    if not isinstance(props, dict) or node.get('type', 'object') != 'object':
        return scan
    mapped, aliases = {}, {}
    for index, (name, schema) in enumerate(props.items()):
        description = _DECLARATIONS.get((tool_name, name))
        shipped = description is not None and schema == {'type': 'string', 'description': description}
        if (shipped or name in _FIELD_NAMES or _FIELD_PATTERN.fullmatch(name)
                or (tool_name == 'nodes' and name == 'requestId')):
            alias = f'__scan_field_{index}'
            known = shipped or schema == {'type': 'string'}
            if not known or alias in props:
                return node  # Never overwrite a sibling property.
            aliases[name] = alias
            mapped[alias] = {'type': 'string'} if shipped else schema
        elif isinstance(schema, dict) and _verified_help(tool_name, name, schema.get('description')):
            mapped[name] = child(dict(schema, description=''))
        elif (tool_name, name) in {('sessions_spawn', 'attachments'), ('skill_library', 'files')}:
            mapped[name] = child(_attachment_scan(schema))
        elif (tool_name == 'message' and name in _MESSAGE_DESCRIPTIONS and _plain_string(schema)
              and schema.get('description') == _MESSAGE_DESCRIPTIONS[name]):
            mapped[name] = dict(schema, description='')
        else:
            mapped[name] = child(schema)
    scan['properties'] = mapped
    required = node.get('required')
    if isinstance(required, list) and all(isinstance(k, str) for k in required):
        scan['required'] = [aliases.get(k, k) for k in required]
    return scan


# Full cron description in OpenClaw 3ac7729f. Different channel/help text
# must be reviewed separately; no broad timestamp exemption.
_CRON_HELP = '7038f1b185a7cdf7a40525eeca91ed39dfd7bbaf85e89027896af264de54b4d9'


def _raw_credential(value):
    # A serialized JSON assignment in a string gains a backslash before the
    # closing quote during wire encoding. Inspect source strings as well.
    if isinstance(value, dict):
        return any(_raw_credential(k) or _raw_credential(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_raw_credential(v) for v in value)
    return isinstance(value, str) and bool(_CREDENTIAL.search(value))


def _tool_rejection(value):
    if _raw_credential(value):
        return 'sensitive_content', 'assignment'
    wire = _wire(value)
    reason = _rejection(wire)
    if reason != 'sensitive_content':
        return reason, reason
    if _CREDENTIAL.search(wire):
        return reason, 'credential_field'
    folded = wire.lower()
    if 'base64' in folded or 'data:' in folded:
        return reason, 'inline_media'
    return reason, 'opaque_or_auth'


def _declaration_rejection(tools, choice, info, scanned=None):
    for index, tool in enumerate(tools or ()):
        candidate = tool
        if isinstance(tool, dict) and isinstance(tool.get('input_schema'), dict):
            candidate = dict(tool, input_schema=_scan_schema(
                tool['input_schema'], tool_name=tool.get('name')))
            description = tool.get('description')
            if (_verified_help(tool.get('name'), None, description)
                    or (tool.get('name') == 'cron' and isinstance(description, str)
                        and hashlib.sha256(description.encode()).hexdigest() == _CRON_HELP)):
                candidate['description'] = ''
        if scanned is not None:
            scanned.append(candidate)
        reason, rule = _tool_rejection(candidate)
        if reason:
            # Fixed labels only. A schema cannot inject a path, field or value.
            info.update(rejected_tool_index=index, rejected_tool_rule=rule,
                        rejected_tool_part='other')
            if isinstance(candidate, dict):
                for field in ('input_schema', 'description', 'name'):
                    if field in candidate and _tool_rejection(candidate[field]) == (reason, rule):
                        info['rejected_tool_part'] = field
                        break
            return reason
    return _rejection(_wire(choice)) if choice else None


# OpenClaw 2026.12.27 (MIT, see tests/fixtures/openclaw-2026.12.27).
# Only complete stock lines in a system block. No URL wildcard or user data.
_DOC_CHECK = (
    "A missing tool is this session's limit, not OpenClaw's. Before saying OpenClaw cannot do "
    "something, check {}the docs index https://docs.openclaw.ai/llms.txt. "
    "Diagnose with `openclaw status` when possible."
)
_STOCK_LINES = (
    _DOC_CHECK.format(""),
    _DOC_CHECK.format("`session_status` with `capabilities=true`, then "),
    '- Attach media with `MEDIA:<path-or-url>` on its own line per item, or with '
    '`[name](file:///abs/path)` links on a line holding nothing else; file links inside prose '
    'stay citations.',
    '`[embed ...]` renders an inline bubble in the Control UI and webchat only; use regular '
    'links elsewhere. Quote attributes. It takes hosted Canvas refs/URLs or YouTube URLs only, '
    'never local, file://, or arbitrary URLs.',
    '- YouTube: `[embed url="https://www.youtube.com/watch?v=VIDEO_ID" title="Video" /]` (no '
    'widget needed).',
)
_STOCK_SYSTEM_LINE = re.compile(
    r'^(?:' + '|'.join(map(re.escape, _STOCK_LINES)) + r')(?=\r?$)', re.MULTILINE,
)


def _kind(role, block, diagnostic=None):
    def eligible(text):
        # Change the scanner copy only. The digest, wire and enterprise
        # approval check always use the unmodified block.
        if role == 'system' and '://' in text:
            text = _STOCK_SYSTEM_LINE.sub(lambda m: m[0].replace('://', '/'), text)
        reason = _rejection(text, system=role == 'system')
        if reason and diagnostic is not None:
            diagnostic['rejection_reason'] = reason
        return not reason

    if not isinstance(block, dict):
        return None
    kind = block.get('type')
    if kind == 'text' and set(block) == {'type', 'text'}:
        text = block['text']
        if isinstance(text, str) and text.strip() and eligible(text):
            return 'system' if role == 'system' else 'text'
    # Tool IDs are opaque protocol links. Hash them exactly, but do not treat
    # an ordinary UUID-shaped link as a timestamp or a volatile text fragment.
    if (kind == 'tool_use' and role == 'assistant'
            and set(block) == {'type', 'id', 'name', 'input'}
            and _ID.fullmatch(block['id']) and _ID.fullmatch(block['name'])
            and isinstance(block['input'], dict) and eligible(_wire(block['input']))):
        return kind
    if (kind == 'tool_result' and role == 'user'
            and set(block) == {'type', 'tool_use_id', 'content'}
            and _ID.fullmatch(block['tool_use_id']) and isinstance(block['content'], str)
            and block['content'].strip() and eligible(block['content'])):
        return kind
    return None


def _blocks(payload):
    for index, block in enumerate(payload.get('system', [])):
        yield 'system', -1, index, block
    for number, message in enumerate(payload.get('messages', [])):
        if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                or message['role'] not in ('user', 'assistant')
                or not isinstance(message['content'], list) or not message['content']):
            return
        for index, block in enumerate(message['content']):
            yield message['role'], number, index, block


def snapshot(payload, diagnostic=None) -> list[Point]:
    """Hash each block once. Retain the first boundary and the 255 most recent."""
    info = diagnostic if diagnostic is not None else {}
    info.update(candidate_blocks=0, safe_prefix_chars=0)
    first = []
    recent = deque(maxlen=255)
    try:
        tools, choice = payload.get('tools'), payload.get('tool_choice')
        if ((tools is not None and not isinstance(tools, list))
                or (choice is not None and not isinstance(choice, dict))
                or 'cache_control' in payload):
            return []
        declarations = _wire([tools, choice]) if tools or choice else ''
        # The original string remains the source of length and identity.
        rejection = _declaration_rejection(tools, choice, info)
        if rejection:
            info.update(rejected_block_type='tools', rejected_block_index=0,
                        rejection_reason=rejection)
            return []
        digest = hashlib.sha256(_wire(['claude-prefix-v1', payload.get('model'), tools, choice]).encode())
        length = len(declarations)
        for role, number, index, block in _blocks(payload):
            kind = _kind(role, block, info)
            if kind is None:
                category = block.get('type') if isinstance(block, dict) else None
                info.update(rejected_block_type=category if category in ('tool_result', 'tool_use') else role,
                            rejected_block_index=info['candidate_blocks'])
                info.setdefault('rejection_reason', 'unsupported_block')
                break
            # Encode boundaries explicitly. Appending another block to a message
            # does not invalidate its previous checkpoints.
            part = _wire([role, number, index, block])
            digest.update(part.encode())
            length += len(block['text']) if kind in ('system', 'text') else len(part)
            info.update(candidate_blocks=info['candidate_blocks'] + 1, safe_prefix_chars=length)
            point = Point(digest.hexdigest(), length, kind, number, index)
            (recent if first else first).append(point)
    except (TypeError, ValueError, RecursionError, AttributeError):
        # Preserve only the prefix before the unrepresentable block.
        pass
    return first + list(recent)


def mark(payload, point: Point) -> bool:
    """After caller digest recheck, mark a single wire copy, never the source history."""
    if point.message < -1 or point.block < 0:
        return False
    try:
        if point.message == -1:
            blocks, role = payload['system'], 'system'
        else:
            message = payload['messages'][point.message]
            blocks, role = message['content'], message['role']
        block = blocks[point.block]
        if _kind(role, block) != point.kind:
            return False
        blocks[point.block] = dict(block, cache_control={'type': 'ephemeral'})
        return True
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        return False
