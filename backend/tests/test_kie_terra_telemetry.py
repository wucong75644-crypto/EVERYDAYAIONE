"""Synthetic Kie Terra receipts and wire continuity, no provider credentials."""
import json
from decimal import Decimal

import pytest

from services.desktop_kie_messages import build_payload
from services.desktop_kie_output import ClaudeOutput, ResponsesOutput
from services.desktop_kie_provider import stream_kie
from services.desktop_kie_usage import cache_sources, normalize
from tests.test_desktop_kie_provider import CALL, GPT, GPT_REPLY, TOOL, wire  # noqa: F401


def _terra(**extra):
    output = ResponsesOutput()
    output.usage = dict(input_tokens=5760, output_tokens=30, **extra)
    return output


@pytest.mark.parametrize('fields,details,sources', [
    ({}, None, ('missing', 'missing')),
    ({'cached_tokens': 0}, {'cached_tokens': 0}, ('usage', 'missing')),
    ({'cache_write_tokens': 0}, {'cache_creation_input_tokens': 0}, ('missing', 'usage')),
    ({'cache_read_input_tokens': 50, 'cache_creation_input_tokens': 15},
     {'cached_tokens': 50, 'cache_creation_input_tokens': 15}, ('usage', 'usage')),
    ({'cached_tokens': 5632, 'cache_write_tokens': 12},
     {'cached_tokens': 5632, 'cache_creation_input_tokens': 12}, ('usage', 'usage')),
    ({'input_tokens_details': {'cached_tokens': 0}, 'cached_tokens': 5632,
      'prompt_tokens_details': {'cache_write_tokens': 0}, 'cache_write_tokens': 70},
     {'cached_tokens': 0, 'cache_creation_input_tokens': 0}, ('conflict', 'conflict')),
    ({'input_tokens_details': {'cached_tokens': 10}, 'cached_tokens': 10,
      'prompt_tokens_details': {'cache_write_tokens': 3}},
     {'cached_tokens': 10, 'cache_creation_input_tokens': 3},
     ('input_tokens_details', 'prompt_tokens_details')),
    ({'input_tokens_details': {'cached_tokens': False}, 'cached_tokens': 123},
     None, ('invalid', 'missing')),
    ({'cached_tokens': -1, 'cache_write_tokens': 'sensitive'}, None, ('invalid', 'invalid')),
    ({'cached_tokens': 5632, 'cache_write_tokens': 129}, None, ('invalid', 'invalid')),
    ({'cached_tokens': 5632, 'cache_write_tokens': 128},
     {'cached_tokens': 5632, 'cache_creation_input_tokens': 128}, ('usage', 'usage')),
])
def test_terra_sources_are_whitelisted(fields, details, sources):
    output = _terra(prompt='private', supplier_extra={'text': 'sensitive'}, **fields)
    assert cache_sources(output) == sources
    receipt = normalize(output)
    assert receipt['prompt_tokens_details'] == details
    assert receipt['prompt_tokens'] == 5760 and receipt['completion_tokens'] == 30


def test_claude_remains_disjoint():
    output = ClaudeOutput()
    output.usage = dict(input_tokens=22, output_tokens=10, cache_read_input_tokens=9351,
                        cache_creation={'ephemeral_5m_input_tokens': 0})
    assert cache_sources(output) == ('usage', 'cache_creation')
    assert normalize(output)['prompt_tokens'] == 9373


@pytest.mark.parametrize('stream', [False, True])
async def test_terra_missing_and_zero_keep_supplier_credits(wire, stream):
    response = dict(GPT_REPLY, usage=_terra(cached_tokens=0).usage, credits_consumed='0.031')
    sent = wire([dict(type='response.completed', response=response)] if stream else response)
    args = dict(stream=stream, max_tokens=100, messages=[dict(role='user', content='ok')])
    chunks = [part async for part in stream_kie(GPT, 'fixture', args)]
    assert len(sent) == 1
    assert chunks[-1].prompt_tokens_details == {'cached_tokens': 0}
    assert chunks[-1].credits_consumed == Decimal('0.031')


def test_terra_multiple_tool_rounds_append_without_mutating_prefix():
    messages = [dict(role='system', content='stable guide ' * 3000 + 'TAIL-842'),
                dict(role='user', content='review')]
    args = dict(messages=messages, max_tokens=420, tools=[TOOL], tool_choice='auto')
    first = build_payload(GPT, args)
    prefix = first['input']
    for i in range(4):
        call_id = 'order-' + str(i)
        result = 'result-' + str(i)
        messages.extend([dict(role='assistant', tool_calls=[dict(CALL, id=call_id)]),
                         dict(role='tool', tool_call_id=call_id, content=result)])
        payload = build_payload(GPT, dict(args, stream=bool(i % 2)))
        assert payload['tools'] == first['tools'] and payload['tool_choice'] == 'auto'
        assert payload['input'][:-2] == prefix
        assert payload['input'][0]['content'][0]['text'].endswith('TAIL-842')
        assert payload['input'][-2] == dict(type='function_call', call_id=call_id,
                                             name='inspect_order', arguments='{"n": 1}')
        assert payload['input'][-1] == dict(type='function_call_output', call_id=call_id, output=result)
        assert 'cache_control' not in json.dumps(payload) and 'previous_response_id' not in payload
        prefix = payload['input']
