"""Final serialized request diagnostics; never logs prompts or tool arguments."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import base64
import zlib

_CAPTURE = ContextVar('model_wire_capture', default=None)
MAX_SCHEMA_BYTES = 64 * 1024
_PRIVATE = ContextVar('model_private_contract_capture', default=False)
MAX_PRIVATE_BYTES = 128 * 1024


@contextmanager
def capture_requests(rows, *, private_contract=False):
    token = _CAPTURE.set(rows)
    policy = _PRIVATE.set(private_contract)
    try:
        yield
    finally:
        _CAPTURE.reset(token)
        _PRIVATE.reset(policy)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode()


def _host_contracts(messages):
    """Keep host decisions, not duplicate user prose, images or transport credentials."""
    result = []
    prefixes = ('[Server main-image workflow]', '[Existing image delivery]', '[Current saved draft action]',
                '[Current action recovery]', '[Internal task continuation:', '[Model-directed execution]')
    def public(value):
        if isinstance(value, dict):
            return {k: public(v) for k, v in value.items() if 'url' not in k.lower()
                    and k not in {'execution_token', 'authorization', 'api_key'}}
        if isinstance(value, list):
            return [public(v) for v in value]
        if isinstance(value, str) and value.startswith(('http://', 'https://', 'data:')):
            return '<media-reference>'
        return value
    for message in messages if isinstance(messages, list) else ():
        if not isinstance(message, dict) or message.get('role') not in {'system', 'developer'}:
            continue
        content = message.get('content', '')
        content = content if isinstance(content, str) else ''.join(p.get('text', '') for p in content if isinstance(p, dict)) if isinstance(content, list) else ''
        if not content.startswith(prefixes) or '\n{' not in content:
            continue
        try:
            data = json.loads('{' + content.rsplit('\n{', 1)[1])
        except (ValueError, TypeError):
            continue
        selected = {k: data[k] for k in ('intent', 'request_context', 'stage', 'continuation_attempt',
            'candidates', 'published_images', 'failed_children') if k in data}
        current = data.get('current_request')
        if isinstance(current, dict):
            selected['current_request'] = {k: current[k] for k in ('input_message_id', 'current_turn', 'resolution') if k in current}
        result.append({'kind': content.split('\n', 1)[0], 'value': public(selected)})
    encoded = _encoded(result)
    return result if len(encoded) <= 16 * 1024 else {'omitted': 'host_context_limit', 'sha256': hashlib.sha256(encoded).hexdigest()}


def record_request(body, protocol):
    """Called after provider-specific conversion, just before transport."""
    try:
        tools = body.get('tools') or []
        encoded = _encoded(tools)
        messages = body.get('messages', body.get('input', []))
        metrics = {'protocol': protocol, 'model': body.get('model'),
                   'function_tools': sum(t.get('type') == 'function' for t in tools),
                   'hosted_tools': [t.get('type') for t in tools if t.get('type') != 'function'],
                   'tool_bytes': len(encoded), 'tool_sha256': hashlib.sha256(encoded).hexdigest(),
                   'input_wire_bytes': len(_encoded(messages)),
                   'message_count': len(messages) if isinstance(messages, list) else 0,
                   'reasoning': body.get('reasoning'), 'enable_thinking': body.get('enable_thinking'),
                   'reasoning_effort': body.get('reasoning_effort'),
                   'max_output_tokens': body.get('max_output_tokens', body.get('max_tokens'))}
        from services.model_gateway import get_model_attempt_context
        attempt = get_model_attempt_context()
        if attempt is not None:
            metrics.update(task_id=attempt.task_id, request_id=attempt.request_id, attempt_id=attempt.attempt_id)
        if isinstance(messages, list):
            sizes = [len(_encoded(m)) for m in messages]
            metrics['role_bytes'] = {role: sum(size for m, size in zip(messages, sizes)
                                              if isinstance(m, dict) and m.get('role') == role)
                                     for role in ('system', 'developer', 'user', 'assistant', 'tool')}
            boundary = next((i for i in range(len(messages) - 1, -1, -1)
                             if isinstance(messages[i], dict) and messages[i].get('role') == 'user'), None)
            metrics['current_user_bytes'] = sizes[boundary] if boundary is not None else 0
            metrics['history_bytes'] = sum(size for i, (m, size) in enumerate(zip(messages, sizes))
                                           if boundary is not None and i < boundary and isinstance(m, dict)
                                           and m.get('role') not in ('system', 'developer'))
            metrics['tool_loop_bytes'] = sum(sizes[boundary + 1:]) if boundary is not None else 0
            def text_content(message):
                content = message.get('content') or ''
                if isinstance(content, str):
                    return content
                return ''.join(p.get('text', '') for p in content if isinstance(p, dict)) if isinstance(content, list) else ''
            prefixes = ('[Turn Skill instructions:', '[Current Skill task]', '[Skill suggestions', '[Available Skills')
            metrics['skill_message_bytes'] = sum(size for m, size in zip(messages, sizes)
                                                if isinstance(m, dict) and m.get('role') in ('system', 'developer')
                                                and text_content(m).startswith(prefixes))
            # Counts structured image parts, never expands/logs image URLs.
            def image_count(value):
                if isinstance(value, list):
                    return sum(image_count(v) for v in value)
                if isinstance(value, dict):
                    return int(value.get('type') in ('image_url', 'input_image')) + sum(
                        image_count(v) for k, v in value.items() if k != 'image_url')
                return 0
            metrics['image_parts'] = image_count(messages)
        rows = _CAPTURE.get()
        if rows is not None and len(rows) < 8:
            row = {**metrics, 'tools_schema': tools if len(encoded) <= MAX_SCHEMA_BYTES else None,
                   'schema_omitted': len(encoded) > MAX_SCHEMA_BYTES}
            if _PRIVATE.get():
                packed = base64.b64encode(zlib.compress(encoded)).decode('ascii')
                row['tool_choice'] = body.get('tool_choice')
                row['input_sha256'] = hashlib.sha256(_encoded(messages)).hexdigest()
                row['host_contexts'] = _host_contracts(messages)
                row['contract_evidence'] = ({'encoding': 'zlib+base64', 'data': packed}
                    if len(packed) <= MAX_PRIVATE_BYTES else {'omitted': 'compressed_contract_limit',
                        'sha256': metrics['tool_sha256']})
            rows.append(row)
        from .chat_stream import publish_chat_stream_summary
        publish_chat_stream_summary({'scope': 'model_wire', **metrics})
    except Exception:
        # Measurement must not change transport, cancellation or billing behavior.
        pass


def retain_contracts(checkpoint, rows, *, input_revision, model_round):
    """Bounded private evidence; never part of a model message or scalar log."""
    saved = checkpoint.get('_model_contract_evidence_v1') or {}
    history = saved.get('rounds', []) if saved.get('input_revision') == input_revision else []
    blobs = dict(saved.get('contracts', {})) if history else {}
    for row in rows:
        if 'contract_evidence' not in row:
            continue
        key = row['tool_sha256']
        blobs[key] = row['contract_evidence']
        history = [*history, {k: v for k, v in row.items() if k not in {'contract_evidence', 'tools_schema'}} | {'model_round': model_round}][-8:]
    keys = {r['tool_sha256'] for r in history}
    blobs = {k: v for k, v in blobs.items() if k in keys}
    while history and len(_encoded({'rounds': history, 'contracts': blobs})) > 1024 * 1024:
        history = history[1:]
        keys = {r['tool_sha256'] for r in history}
        blobs = {k: v for k, v in blobs.items() if k in keys}
    checkpoint['_model_contract_evidence_v1'] = {'input_revision': input_revision, 'rounds': history, 'contracts': blobs}
