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


def _kind(role, block, diagnostic=None):
    def eligible(text):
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
        rejection = _rejection(declarations)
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
