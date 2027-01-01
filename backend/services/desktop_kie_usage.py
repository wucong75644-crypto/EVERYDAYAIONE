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


def _counter(candidates):
    """Prefer the first present field. A reported zero is authoritative."""
    found = [(origin, _count(obj[key])) for origin, obj, key in candidates if key in obj]
    if not found:
        return None, 'missing'
    source, value = found[0]
    if value is None:
        return None, 'invalid'
    if any(n != value for _, n in found[1:]):
        source = 'conflict'
    return value, source


def _inclusive(usage, protocol, prompt):
    chat = _nested(usage, 'prompt_tokens_details')
    reads = [('prompt_tokens_details', chat, 'cached_tokens')]
    writes = [('prompt_tokens_details', chat, 'cache_write_tokens')]
    if protocol == 'kie.responses':
        native = _nested(usage, 'input_tokens_details')
        reads.insert(0, ('input_tokens_details', native, 'cached_tokens'))
        writes.insert(0, ('input_tokens_details', native, 'cache_write_tokens'))
        reads.extend([('usage', usage, 'cached_tokens'), ('usage', usage, 'cache_read_input_tokens')])
        writes.extend([('usage', usage, 'cache_write_tokens'), ('usage', usage, 'cache_creation_input_tokens')])
    read, rs = _counter(reads)
    write, ws = _counter(writes)
    if (read or 0) + (write or 0) > prompt:
        # Invalid details must not change the bill or become a reported zero.
        return None, None, ('invalid', 'invalid')
    return read, write, (rs, ws)


def cache_sources(output):
    """Diagnostic labels only. No provider-defined keys or values enter logs."""
    usage = output.usage
    if not isinstance(usage, dict):
        return 'invalid', 'invalid'
    if output.protocol == 'kie.messages':
        _, read_source = _counter([('usage', usage, 'cache_read_input_tokens')])
        if _count(usage.get('cache_creation_input_tokens')) is not None:
            return read_source, 'usage'
        if _claude_write(usage) is not None:
            return read_source, 'cache_creation'
        present = 'cache_creation_input_tokens' in usage or 'cache_creation' in usage
        return read_source, 'invalid' if present else 'missing'
    prompt = _count(output.tokens()[0])
    if prompt is None:
        return 'invalid', 'invalid'
    return _inclusive(usage, output.protocol, prompt)[2]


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
        read, write, _ = _inclusive(usage, output.protocol, prompt)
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
