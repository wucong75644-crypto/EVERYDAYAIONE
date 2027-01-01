"""Compare serialized provider inputs, not synthetic hit percentages."""
import json

import pytest

from services.adapters.dashscope.responses import chat_messages, response_input
from services.desktop_kie_messages import build_payload
from tests.test_desktop_kie_provider import GPT, TOOL


@pytest.mark.parametrize('rounds', [100, 200])
@pytest.mark.parametrize('channel', ['terra', 'bailian-chat', 'bailian-responses'])
def test_client_compaction_restarts_only_the_changed_suffix(rounds, channel):
    stable = [dict(role='system', content='Only inspect the synthetic inventory.'),
              dict(role='user', content='Remember item BLUE and keep the original goal.')]
    messages = list(stable)
    previous, controls = [], None
    for n in range(1, rounds + 1):
        revised = n % 25 == 0
        if revised:
            # Synthetic client-side summary; backend must preserve the exact
            # original order and both halves of the retained tool exchanges.
            messages = [*stable, dict(role='assistant', content=f'BLUE progress {n}'), *messages[-4:]]
        key = f'op_{n}'
        messages += [
            dict(role='assistant', content=None, tool_calls=[
                dict(type='function', id=key, function=dict(name='inspect_order', arguments='{}'))]),
            dict(role='tool', tool_call_id=key, content='item ' * 400 + key),
        ]
        if channel == 'terra':
            payload = build_payload(GPT, dict(messages=messages, tools=[TOOL], max_tokens=128))
            assert not {'cache_control', 'previous_response_id', 'prompt_cache_key'} & payload.keys()
            wire = payload.pop('input')
            if controls is None:
                controls = payload
            assert controls == payload
        elif channel == 'bailian-chat':
            wire = chat_messages(messages, cache=False)
        else:
            wire = response_input(messages, 'qwen3.8-flash')
        encoded = [json.dumps(item, ensure_ascii=False) for item in wire]
        if previous:
            unchanged = 2 if revised else len(previous)
            assert encoded[:unchanged] == previous[:unchanged]
            if revised:
                assert encoded[2] != previous[2]
        assert 'BLUE' in encoded[1]
        if revised:
            assert all(encoded.count(item) == 1 for item in previous[-4:])
        assert key in encoded[-2] and key in encoded[-1]
        previous = encoded
