"""Wire and stream diagnostics. Neither prompts nor response text enter telemetry."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json

_CAPTURE = ContextVar('model_wire_capture', default=None)
MAX_SCHEMA_BYTES = 64 * 1024


@contextmanager
def capture_requests(rows):
    # Gateway iterates a provider in a new task per chunk. Share the bounded
    # capture, but keep incremental hash objects outside serializable rows.
    token = _CAPTURE.set((rows, {}))
    try:
        yield
    finally:
        _CAPTURE.reset(token)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode()


# Only protocol vocabulary enters the compact history. Never include dynamic
# descriptions, IDs, enum values, examples or caller-defined property names.
_SHAPE_FIELDS = frozenset((
    'content_source content_ref artifact_id revision item_index draft options body blocks '
    'resolution aspect_ratio prompt materials items base updates workflow required_skills'
).split())


def _surface(tools):
    for tool in tools:
        fn = tool.get('function') or tool
        if fn.get('name') != 'generate_image':
            continue
        schema = fn.get('parameters') or {}
        def shape(node, depth):
            if not depth or not isinstance(node, dict):
                return {}
            fields = node.get('properties') or {}
            result = {key: shape(fields[key], depth - 1) for key in sorted(_SHAPE_FIELDS.intersection(fields))}
            for union in ('oneOf', 'anyOf', 'allOf'):
                if isinstance(node.get(union), list):
                    result[union] = [shape(branch, depth - 1) for branch in node[union][:5]]
            if isinstance(node.get('required'), list):
                result['required'] = sorted(_SHAPE_FIELDS.intersection(node['required']))
            return result
        result = shape(schema, 4)
        return result if len(_encoded(result)) <= 2048 else {'truncated': True}
    return None


def _call_digest(value):
    if isinstance(value, str) and value:
        return hashlib.sha256(value.encode('utf-8', errors='surrogatepass')).hexdigest()
    return None


def _feedback_fingerprints(messages):
    """Correlate tool outputs on the serialized wire without retaining any content."""
    receipts = []
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'tool':
            key, result = message.get('tool_call_id'), message.get('content')
        elif message.get('type') == 'function_call_output':
            key, result = message.get('call_id'), message.get('output')
        else:
            continue
        if digest := _call_digest(key):
            receipts.append({'call_sha256': digest, 'result_sha256': hashlib.sha256(_encoded(result)).hexdigest()})
            if len(receipts) == 16:
                break
    return receipts[::-1]


def record_turn_projection(rows, text, has_calls):
    """The last request carries the whole turn's text projection, not a delivery receipt."""
    if rows and isinstance(text, str):
        rows[-1]['turn_projection'] = {
            'chars': len(text), 'has_calls': has_calls,
            'sha256': hashlib.sha256(text.encode('utf-8', errors='surrogatepass')).hexdigest(),
        }


def checkpoint_requests(checkpoint, rows, model_round, mode, effort):
    checkpoint['_model_wire_v1'] = [
        {**row, 'requested_mode': mode, 'requested_effort': effort} for row in rows]
    history = checkpoint.setdefault('_model_wire_history_v1', [])
    for index, row in enumerate(rows):
        history.append({'round': model_round, 'wire_index': index,
                        'requested_mode': mode, 'requested_effort': effort,
                        **{key: row.get(key) for key in (
                            'protocol', 'model', 'enable_thinking', 'reasoning_effort', 'reasoning',
                            'tool_bytes', 'tool_sha256', 'image_parts', 'function_tools',
                            'image_surface', 'schema_omitted', 'tool_feedback', 'stream', 'turn_projection')}})
    del history[:-24]


def record_request(body, protocol):
    """Called after provider-specific conversion, just before transport."""
    try:
        tools = body.get('tools') or []
        encoded = _encoded(tools)
        messages = body.get('messages', body.get('input', []))
        from .website_wire import measure
        sizes = measure(messages, body, protocol) if isinstance(messages, list) else None
        # Compact JSON array = message bytes, delimiters and commas. Avoid
        # creating another complete copy of long multimodal histories.
        wire_bytes = sum(sizes) + max(1, len(sizes)) + 1 if sizes is not None else len(_encoded(messages))
        reasoning = body.get('reasoning')
        if isinstance(reasoning, dict):
            reasoning = {key: reasoning[key] for key in ('enabled', 'effort')
                         if isinstance(reasoning.get(key), (bool, str))}
        else:
            reasoning = None
        metrics = {'protocol': protocol, 'model': body.get('model'),
                   'function_tools': sum(t.get('type') == 'function' for t in tools),
                   'hosted_tools': [t.get('type') for t in tools if t.get('type') != 'function'],
                   'tool_bytes': len(encoded), 'tool_sha256': hashlib.sha256(encoded).hexdigest(),
                   'input_wire_bytes': wire_bytes,
                   'message_count': len(messages) if isinstance(messages, list) else 0,
                   'reasoning': reasoning, 'enable_thinking': body.get('enable_thinking'),
                   'reasoning_effort': body.get('reasoning_effort'),
                   'max_output_tokens': body.get('max_output_tokens', body.get('max_completion_tokens', body.get('max_tokens')))}
        from services.model_gateway import get_model_attempt_context
        attempt = get_model_attempt_context()
        if attempt is not None:
            metrics.update(task_id=attempt.task_id, request_id=attempt.request_id, attempt_id=attempt.attempt_id)
        if isinstance(messages, list):
            metrics["tool_feedback"] = _feedback_fingerprints(messages)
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
        capture = _CAPTURE.get()
        if capture is not None:
            rows, streams = capture
            key = metrics.get('attempt_id')
            streams.pop(key, None)
            if len(rows) < 8:
                rows.append({**metrics, 'image_surface': _surface(tools),
                             'tools_schema': tools if len(encoded) <= MAX_SCHEMA_BYTES else None,
                             'schema_omitted': len(encoded) > MAX_SCHEMA_BYTES})
                streams[key] = _StreamEvidence(rows[-1])
        from .chat_stream import publish_chat_stream_summary
        publish_chat_stream_summary({'scope': 'model_wire', **metrics})
    except Exception:
        # Measurement must not change transport, cancellation or billing behavior.
        pass


class _StreamEvidence:
    """Independent channel digests so completed snapshots never double-count deltas."""

    def __init__(self, row):
        self.row = row
        self.digests = {}

    def observe(self, key):
        counts = self.row.setdefault('stream', {})
        counts[key] = counts.get(key, 0) + 1

    def add(self, stage, channel, text):
        if not isinstance(text, str) or not text:
            return
        key = (stage, channel)
        if key not in self.digests:
            self.digests[key] = hashlib.sha256()
        digest = self.digests[key]
        digest.update(text.encode('utf-8', errors='surrogatepass'))
        group = self.row.setdefault('stream', {}).setdefault(stage, {})
        summary = group.setdefault(channel, {'parts': 0, 'chars': 0})
        summary['parts'] += 1
        summary['chars'] += len(text)
        summary['sha256'] = digest.hexdigest()


def record_responses_event(event):
    """Observe standard Responses fields before parsing. Never retain arbitrary event data."""
    capture = _CAPTURE.get()
    if capture is None:
        return
    try:
        from services.model_gateway import get_model_attempt_context
        attempt = get_model_attempt_context()
        stream = capture[1].get(attempt.attempt_id if attempt else None)
        if stream is None:
            return
        stream.observe('responses_events')
        kind = event.get('type')
        if kind == 'response.output_text.delta':
            stream.add('delta', 'text', event.get('delta'))
        elif kind in ('response.reasoning_text.delta', 'response.reasoning_summary_text.delta'):
            stream.add('delta', 'thinking', event.get('delta'))
        elif kind == 'response.output_text.done':
            stream.add('text_done', 'text', event.get('text'))
        elif kind in ('response.output_item.done', 'response.completed', 'response.incomplete'):
            if kind == 'response.output_item.done':
                stage, items = 'item_done', [event['item']]
            else:
                stage, items = 'terminal', event['response'].get('output') or []
            for item in items:
                if item.get('type') == 'message':
                    for part in item.get('content') or []:
                        if part.get('type') == 'output_text':
                            stream.add(stage, 'text', part.get('text'))
                elif item.get('type') == 'reasoning':
                    for part in item.get('summary') or []:
                        stream.add(stage, 'thinking', part.get('text'))
    except Exception:
        # Diagnostics must not affect parsing, error classification or retries.
        pass


def record_gateway_chunk(chunk):
    capture = _CAPTURE.get()
    if capture is None:
        return
    try:
        stream = capture[1].get(chunk.attempt_context.attempt_id)
        if stream is not None:
            stream.observe('gateway_chunks')
            stream.add('gateway', 'text', chunk.content)
            stream.add('gateway', 'thinking', chunk.thinking_content)
    except Exception:
        pass


def record_response(runtime, model_round, finish_reason, calls, *, proposal_arguments=None):
    """Bounded per-round evidence; content remains in its private proposal ledger."""
    if runtime is None:
        return
    from services.adapters.dashscope.call_identity import wire_call_id
    from services.tools.argument_validation import decode_tool_arguments
    values = []
    for call in calls:
        raw = call.get('arguments', '')
        encoded = raw.encode('utf-8', errors='surrogatepass')
        value = {'name':call.get('name'), 'argument_bytes':len(encoded),
                 'argument_sha256':hashlib.sha256(encoded).hexdigest()}
        if call_digest := _call_digest(call.get('id')):
            value['call_sha256'] = call_digest
            try:
                wire = wire_call_id(call['id'])
            except UnicodeError:
                pass  # Invalid transport identities must not break diagnostics.
            else:
                if wire != call['id']:
                    value['wire_call_sha256'] = _call_digest(wire)
        try:
            decode_tool_arguments(raw, proposal=proposal_arguments, call=call)
            value['json_valid'] = True
        except (ValueError, TypeError, RecursionError) as error:
            value['json_valid'] = False
            if isinstance(error,json.JSONDecodeError):
                value['character_offset'] = error.pos
        values.append(value)
    rows = runtime.checkpoint_base.setdefault('_model_responses_v1', [])
    rows.append({'round':model_round,'finish_reason':finish_reason,'calls':values[:16]})
    del rows[:-48]
