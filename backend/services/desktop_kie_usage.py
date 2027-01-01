"""KIE terminal counters. Values are snapshots, not incremental billable units."""


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _nested(usage, name):
    value = usage.get(name)
    return value if isinstance(value, dict) else {}


def _claude_write(usage):
    total = _count(usage.get('cache_creation_input_tokens'))
    if total is not None:
        return total
    creation = _nested(usage, 'cache_creation')
    values = [_count(creation[k]) for k in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')
              if k in creation]
    if values and None not in values:
        return _count(sum(values))
    return None


def normalize(output):
    usage = output.usage
    prompt, completion = output.tokens()
    if _count(prompt) is None or _count(completion) is None:
        raise ValueError('Invalid KIE usage')
    if output.protocol == 'kie.messages':
        read = _count(usage.get('cache_read_input_tokens'))
        write = _claude_write(usage)
        # Claude reports uncached input separately. Both other protocols already
        # include cache hits in their top-level input totals.
        prompt += (read or 0) + (write or 0)
    else:
        # Some Responses receipts use Chat Completions aliases. Prefer native
        # counters (including zero) per field; never add duplicate aliases.
        fallback = _nested(usage, 'prompt_tokens_details')
        native = _nested(usage, 'input_tokens_details') if output.protocol == 'kie.responses' else {}
        read = _count(native.get('cached_tokens', fallback.get('cached_tokens')))
        write = _count(native.get('cache_write_tokens', fallback.get('cache_write_tokens')))
    if not prompt + completion or _count(prompt + completion) is None:
        raise ValueError('Invalid KIE usage')
    inputs = {}
    if read is not None and read <= prompt:
        inputs['cached_tokens'] = read
    if write is not None and write <= prompt:
        inputs['cache_creation_input_tokens'] = write
    reasoning = _count(_nested(usage, 'output_tokens_details' if output.protocol == 'kie.responses'
                               else 'completion_tokens_details').get('reasoning_tokens'))
    outputs = {'reasoning_tokens': reasoning} if reasoning is not None and reasoning <= completion else None
    return dict(prompt_tokens=prompt, completion_tokens=completion,
                prompt_tokens_details=inputs or None, completion_tokens_details=outputs,
                cached_tokens=inputs.get('cached_tokens', 0),
                cache_creation_input_tokens=inputs.get('cache_creation_input_tokens', 0))
