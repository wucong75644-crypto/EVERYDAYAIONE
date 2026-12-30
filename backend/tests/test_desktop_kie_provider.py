"""Offline transport tests with synthetic private images, IDs and tool arguments."""
import json
from decimal import Decimal

import httpx
import pytest

from services.adapters.kie.client import KieClient
from services.desktop_chat import ChatRequest, Completion
from services.desktop_inference import InferenceError
from services.desktop_kie_provider import KieRejected, build_payload, stream_kie
from services.model_dispatch import DispatchEvidence, bind_dispatch

HAIKU, SONNET, GPT, GEMINI = 'claude-haiku-5-5', 'claude-sonnet-5-6', 'gpt-6-1-terra', 'gemini-4-hydrogen'
TEXT = {'role': 'user', 'content': 'show status'}
TOOL = {'type': 'function', 'function': {'name': 'inspect_order', 'parameters': {'type': 'object'}}}
CALL = {'type': 'function', 'function': {'name': 'inspect_order', 'arguments': '{"n": 1}'}, 'id': 'order'}
IMAGE = dict(type='image_url', image_url={'url': 'https://fixture.invalid/private.png'})
USAGE = dict(input_tokens=790, output_tokens=198)
CLAUDE_REPLY = dict(type='message', role='assistant', usage=USAGE, stop_reason='tool_use',
                    content=[dict(type='tool_use', id='order', name='inspect_order', input={'n': 1})],
                    credits_consumed=0.02)
GPT_REPLY = dict(status='completed', usage=USAGE, credits_consumed='0.100001',
                 output=[dict(type='reasoning', summary=[]),
                         dict(type='function_call', call_id='order', name='inspect_order',
                              arguments='{"n": 1}')])
GEMINI_REPLY = dict(choices=[dict(message=dict(content='blue'), finish_reason='stop')],
                    usage=dict(prompt_tokens=790, completion_tokens=198), credits_consumed=0.01)


@pytest.fixture
def wire(monkeypatch):
    sent = []

    def handler(req):
        assert req.url.host == 'api.kie.ai'
        sent.append((req.url.path, json.loads(req.content)))
        return wire.reply

    async def _client(self):
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, transport=httpx.MockTransport(handler))
        return self._client

    def wire(reply, status=200):
        if isinstance(reply, list):
            body = ''.join('data: ' + json.dumps(e) + '\n\n' for e in reply) + 'data: [DONE]\n\n'
            wire.reply = httpx.Response(status, text=body, headers={'content-type': 'text/event-stream'})
        else:
            wire.reply = httpx.Response(status, json=reply)
        return sent

    monkeypatch.setattr(KieClient, '_get_client', _client)
    return wire


async def run(model, stream=False):
    args = dict(messages=[dict(role='user', content=[IMAGE])], max_tokens=420, stream=stream,
                tools=None if model == GEMINI else [TOOL], tool_choice=None, temperature=None)
    completion = Completion('req', ChatRequest(model=model, **args))
    evidence = DispatchEvidence()
    with bind_dispatch(evidence):
        async for chunk in stream_kie(model, 'fixture', args):
            completion.consume(chunk)
    assert not evidence.seal_if_unsent()
    completion.verify()
    assert completion.usage == dict(prompt_tokens=790, completion_tokens=198, total_tokens=988)
    return completion


@pytest.mark.asyncio
@pytest.mark.parametrize('model,reply,path,cost', [
    (HAIKU, CLAUDE_REPLY, '/claude/v1/messages', '0.02'),
    (SONNET, CLAUDE_REPLY, '/claude/v1/messages', '0.02'),
    (GPT, GPT_REPLY, '/codex/v1/responses', '0.100001'),
    (GEMINI, GEMINI_REPLY, '/gemini-4-hydrogen-openai/v1/chat/completions', '0.01'),
])
async def test_completion_and_tool_continuation(wire, model, reply, path, cost):
    sent = wire(reply)
    completion = await run(model)
    assert completion.api_credits == Decimal(cost)
    (target, payload), = sent
    assert target == path and payload['stream'] is False
    assert 'fixture.invalid/private.png' in json.dumps(payload)
    if model == GEMINI:
        assert not completion.calls and completion.content == ['blue']
        return
    assert completion.calls[0] == CALL
    history = [TEXT, completion.response()['choices'][0]['message'],
               dict(role='tool', tool_call_id='order', content='receipt')]
    follow = build_payload(model, dict(messages=history, max_tokens=420, tools=[TOOL]))
    if model == GPT:
        assert follow['input'][-1] == dict(type='function_call_output', call_id='order', output='receipt')
        assert follow['input'][-2]['type'] == 'function_call'
        assert follow['tools'][0]['name'] == 'inspect_order'
    else:
        result, = follow['messages'][-1]['content']
        assert result == dict(type='tool_result', tool_use_id='order', content='receipt')
        assert ('thinkingFlag' in follow) == (model == HAIKU)


@pytest.mark.asyncio
async def test_claude_stream(wire):
    wire([
        dict(type='message_start', message={'usage': {'input_tokens': 790, 'output_tokens': 1}}),
        dict(type='content_block_delta', index=0, delta={'type': 'thinking_delta', 'thinking': 'omit'}),
        dict(type='content_block_delta', index=1, delta={'type': 'text_delta', 'text': 'status'}),
        dict(type='content_block_start', index=2,
             content_block=dict(type='tool_use', id='order', name='inspect_order', input={})),
        *[dict(type='content_block_delta', index=2, delta=dict(type='input_json_delta', partial_json=s))
          for s in ('{"n":', ' 1}')],
        dict(type='content_block_stop', index=2),
        dict(type='message_delta', delta={'stop_reason': 'tool_use'}, usage={'output_tokens': 198}),
        dict(type='message_stop', credits_consumed=0.02),
    ])
    completion = await run(HAIKU, True)
    assert completion.content == ['status']
    assert completion.api_credits == Decimal('0.02')
    assert completion.calls[0] == CALL


@pytest.mark.asyncio
async def test_gpt_stream(wire):
    wire([dict(type='response.output_text.delta', delta='ok'),
          dict(type='response.function_call_arguments.delta', delta='{"n":'),
          dict(type='response.completed', response=GPT_REPLY)])
    completion = await run(GPT, True)
    assert completion.content == ['ok']
    assert completion.calls[0] == CALL
    assert completion.api_credits == Decimal('0.100001')


@pytest.mark.asyncio
async def test_gemini_usage_in_separate_tail(wire):
    wire([dict(choices=[dict(delta=dict(content='ok'))]),
          dict(choices=[dict(delta={}, finish_reason='stop')]), dict(GEMINI_REPLY, choices=[])])
    completion = await run(GEMINI, True)
    assert completion.content == ['ok']
    assert completion.api_credits == Decimal('0.01')


@pytest.mark.asyncio
@pytest.mark.parametrize('status,reply,error', [
    (401, {}, KieRejected), (200, dict(code=402, msg='balance'), KieRejected),
    (503, dict(error='private'), ValueError),
    (200, dict(CLAUDE_REPLY, credits_consumed=None), ValueError),
    (200, dict(CLAUDE_REPLY, credits_consumed='NaN'), ValueError),
    (200, dict(CLAUDE_REPLY, credits_consumed=-0.1), ValueError),
    (200, dict(CLAUDE_REPLY, usage={}), ValueError),
    (200, [dict(type='message_delta', usage=USAGE, delta={'stop_reason': 'end_turn'},
                credits_consumed=0.01)], ValueError),
])
async def test_billing_refusal_or_unknown_no_replay(wire, status, reply, error):
    sent = wire(reply, status)
    with pytest.raises(error):
        await run(HAIKU, isinstance(reply, list))
    assert len(sent) == 1


def test_no_unsupported_tool_fallback():
    with pytest.raises(InferenceError):
        build_payload(GEMINI, dict(messages=[TEXT], tools=[TOOL], max_tokens=300))
    with pytest.raises(InferenceError):
        build_payload(GPT, dict(messages=[TEXT], tools=[TOOL], tool_choice='required', max_tokens=300))
