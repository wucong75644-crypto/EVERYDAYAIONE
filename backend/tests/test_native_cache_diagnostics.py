"""Personal prefix rejection metadata stays aggregate-only at the usage sink."""
from uuid import uuid4

import pytest

from services.desktop_kie_provider import stream_kie
from tests.test_kie_cache_decisions import capture
from tests.test_long_cache import HAIKU, start, task, CLAUDE_REPLY, isolated, wire  # noqa: F401


@pytest.mark.parametrize('location,value,category', [
    ('tools', 'https://github.com/openclaw/openclaw', 'unapproved_url'),
    ('system', 'https://community.openclaw.ai/?x=redacted', 'unapproved_url'),
    ('system', 'token=redacted', 'sensitive_content'),
    ('user', 'timestamp: redacted', 'volatile_content'),
    ('user', 'https://private.invalid/redacted', 'unapproved_url'),
])
async def test_rejection_in_receipt(monkeypatch, isolated, wire, location, value, category):
    latest = capture(monkeypatch)
    args = task()
    args['messages'] = [dict(m) for m in args['messages']]
    args['messages'][0]['content'] += '\nSource: https://github.com/openclaw/openclaw'
    if location == 'tools':
        args['tools'][0]['function']['description'] = value
    else:
        args['messages'][int(location == 'user')]['content'] += '\n' + value
    key = str(uuid4())
    plan, info = await start(args, HAIKU, key=key)
    sent = wire(dict(CLAUDE_REPLY, usage=dict(input_tokens=8324, output_tokens=4,
                cache_read_input_tokens=0, cache_creation_input_tokens=0)))
    chunks = [c async for c in stream_kie(HAIKU, 'mock', dict(
        args, _kie_cache=plan, _kie_order=key, _kie_decision=info))]
    assert len(sent) == 1 and chunks[-1].prompt_tokens == 8324
    row = latest()
    partial = location == 'user'
    assert row['candidate_blocks'] == row['rejected_block_index'] == int(partial)
    assert (row['safe_prefix_chars'] > 0) == partial
    assert row['rejected_block_type'] == location
    assert row['rejection_reason'] == category
    assert row['reason'] == ('insufficient_reuse' if partial else category)
    assert not row['write_requested'] and value not in str(row) and 'redacted' not in str(row)
