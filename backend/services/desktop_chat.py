"""Desktop Chat Completions protocol. Tool calls are data for the local host."""

import json
import math
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.adapters.dashscope.chat_adapter import DESKTOP_SAMPLING
from services.desktop_catalog import DESKTOP_PRICES
from services.desktop_inference import InferenceError
from services.desktop_workspace_inputs import AssetId
from services.model_cache_usage import public_details


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class FunctionName(Input):
    name: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')


class Definition(FunctionName):
    description: str | None = None
    parameters: dict | None = None
    strict: bool | None = None


class Tool(Input):
    type: Literal['function']
    function: Definition


class ToolChoice(Input):
    type: Literal['function']
    function: FunctionName


class CallArguments(FunctionName):
    arguments: str


class ToolCall(Input):
    id: str = Field(min_length=1, max_length=256)
    type: Literal['function']
    function: CallArguments


class TextPart(Input):
    type: Literal['text']
    text: str = Field(min_length=1)


class InlineMedia(Input):
    url: str = Field(min_length=1, repr=False)


class WorkspaceMedia(Input):
    asset_id: AssetId


class ImagePart(Input):
    type: Literal['image_url']
    image_url: InlineMedia | WorkspaceMedia


class VideoPart(Input):
    type: Literal['video_url']
    video_url: InlineMedia | WorkspaceMedia


ContentPart = Annotated[TextPart | ImagePart | VideoPart, Field(discriminator='type')]


class Message(Input):
    role: Literal['system', 'user', 'assistant', 'tool']
    content: str | Annotated[list[ContentPart], Field(min_length=1, max_length=64)] | None = None
    tool_calls: list[ToolCall] | None = Field(default=None, min_length=1)
    tool_call_id: str | None = Field(default=None, min_length=1, max_length=256)


class StreamOptions(Input):
    include_usage: bool = False


class ChatRequest(Input):
    model: str = Field(min_length=1, max_length=128)
    messages: list[Message] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    tools: list[Tool] | None = Field(default=None, min_length=1)
    tool_choice: Literal['auto', 'none', 'required'] | ToolChoice | None = None
    stream_options: StreamOptions | None = None

    @model_validator(mode='before')
    @classmethod
    def protocol_controls(cls, data):
        # Only protocol envelopes. Tool schemas, arguments and results are opaque.
        if not isinstance(data, dict):
            return data
        clean = data.copy()
        for key in ('cache_control', 'prompt_cache_key', 'prompt_cache_retention'):
            clean.pop(key, None)
        if clean.get('store') is False:
            del clean['store']

        def strip_marker(item):
            if isinstance(item, dict):
                return {k: v for k, v in item.items() if k != 'cache_control'}
            return item

        if isinstance(clean.get('tools'), list):
            clean['tools'] = [strip_marker(t) for t in clean['tools']] or None
        if isinstance(clean.get('messages'), list):
            clean['messages'] = [strip_marker(m) for m in clean['messages']]
            for msg in clean['messages']:
                if isinstance(msg, dict) and isinstance(msg.get('content'), list):
                    msg['content'] = [strip_marker(p) for p in msg['content']]
        return clean

    @model_validator(mode='after')
    def check(self):
        if self.max_tokens and self.max_completion_tokens:
            raise ValueError('Choose a single output bound')
        if self.stream_options and not self.stream:
            raise ValueError('stream_options requires streaming')
        if self.tool_choice and not self.tools:
            raise ValueError('Missing tools')
        names = [tool.function.name for tool in self.tools or []]
        if len(names) != len(set(names)):
            raise ValueError('Duplicate tool')
        if isinstance(self.tool_choice, ToolChoice) and self.tool_choice.function.name not in names:
            raise ValueError('Unlisted tool')
        pending, seen = set(), set()
        for msg in self.messages:
            if msg.role == 'system' and isinstance(msg.content, list):
                if not all(isinstance(part, TextPart) for part in msg.content):
                    raise ValueError('System messages accept only text')
                msg.content = ''.join(part.text for part in msg.content)
            if isinstance(msg.content, list) and msg.role != 'user':
                raise ValueError('Only user messages accept content parts')
            if msg.role == 'tool':
                if msg.tool_call_id not in pending or msg.content is None or msg.tool_calls:
                    raise ValueError('Unmatched tool result')
                pending.remove(msg.tool_call_id)
                continue
            if pending or msg.tool_call_id is not None:
                raise ValueError('Incomplete tool results')
            if msg.tool_calls:
                if msg.role != 'assistant':
                    raise ValueError('Only assistant can call tools')
                for call in msg.tool_calls:
                    if call.id in seen:
                        raise ValueError('Duplicate call ID')
                    seen.add(call.id)
                    pending.add(call.id)
            elif msg.content is None:
                raise ValueError('Missing message content')
        if pending:
            raise ValueError('Missing tool result')
        return self

    def sampling(self, model):
        max_tokens = self.max_tokens or self.max_completion_tokens or model.max_output_tokens
        uses_tools = self.tools or any(m.tool_calls or m.role == 'tool' for m in self.messages)
        if (max_tokens > model.max_output_tokens or (self.stream and not model.stream)
                or (uses_tools and not model.tools)):
            raise InferenceError(400, 'unsupported_capability', '该模型不支持请求的参数或能力')
        args = self.model_dump(exclude_none=True, include={
            'messages', 'temperature', 'tools', 'tool_choice',
        })
        args['max_tokens'] = max_tokens
        args['desktop_sampling'] = DESKTOP_SAMPLING
        if model.model_id == 'qwen4-max':
            args.update(thinking_mode='deep_think', reasoning_effort='high')
        elif model.model_id == 'qwen4-35b-a3b':
            args['thinking_mode'] = 'disabled'
        return args


def estimate_credits(session, input_tokens, output_tokens):
    price = DESKTOP_PRICES.get(session.model_id)
    if price is not None:
        # Same per-direction truncation as DashScopeChatAdapter. Do not use its
        # one-credit fallback for models without a website adapter tariff.
        return (input_tokens * price.credits_per_1m_input // 1_000_000
                + output_tokens * price.credits_per_1m_output // 1_000_000)
    return session.estimate_cost_unified(
        input_tokens=input_tokens, output_tokens=output_tokens,
    ).estimated_credits


def actual_credits(session, usage, api_credits):
    """The desktop pays only the inference cost, without a website agent charge."""
    if api_credits is not None:
        if (type(api_credits) not in (int, float) or not math.isfinite(api_credits)
                or api_credits < 0):
            raise ValueError('Invalid provider cost')
        return math.ceil(api_credits)
    return estimate_credits(session, usage['prompt_tokens'], usage['completion_tokens'])


class Completion:
    """Consume one provider stream for both JSON and SSE responses."""

    def __init__(self, request_id, body):
        self.meta = dict(id=f'chatcmpl-{request_id}', created=int(time.time()), model=body.model)
        self.names = {t.function.name for t in body.tools or []}
        if body.tool_choice == 'none':
            self.names = set()
        if isinstance(body.tool_choice, ToolChoice):
            self.names = {body.tool_choice.function.name}
        self.content = []
        self.calls = {}
        self.finish_reason = None
        self.usage = None
        self.usage_details = {}
        self.api_credits = None
        self.first = True
        self.dispatch_evidence = None

    def consume(self, chunk):
        if chunk.credits_consumed is not None:
            self.api_credits = chunk.credits_consumed
        if chunk.prompt_tokens or chunk.completion_tokens:
            counts = chunk.prompt_tokens, chunk.completion_tokens
            if (any(type(n) is not int or n < 0 for n in counts)
                    or sum(counts) >= 2**53 or self.usage is not None):
                self.usage = None
                raise ValueError('Invalid provider usage')
            self.usage = dict(prompt_tokens=counts[0], completion_tokens=counts[1],
                              total_tokens=sum(counts))
            # Cache counters are informational and do not change settlement.
            self.usage_details = public_details(chunk)
        if self.finish_reason and (chunk.finish_reason or chunk.content or chunk.tool_calls):
            raise ValueError('Output after finish')
        delta = {}
        if chunk.content:
            self.content.append(chunk.content)
            delta['content'] = chunk.content
        for part in chunk.tool_calls or []:
            if type(part.index) is not int or part.index < 0:
                raise ValueError('Invalid tool index')
            fragment = part.arguments_delta or ''
            item = dict(index=part.index, function=dict(arguments=fragment))
            if part.index not in self.calls:
                if not part.id or part.name not in self.names:
                    raise ValueError('Missing tool identity or unknown name')
                if any(c['id'] == part.id for c in self.calls.values()):
                    raise ValueError('Duplicate provider call ID')
                item.update(id=part.id, type='function')
                item['function']['name'] = part.name
                self.calls[part.index] = dict(id=part.id, type='function',
                                              function=dict(name=part.name, arguments=''))
            call = self.calls[part.index]
            if (part.id and part.id != call['id']) or (part.name and part.name != call['function']['name']):
                raise ValueError('Changed tool identity')
            call['function']['arguments'] += fragment
            delta.setdefault('tool_calls', []).append(item)
        if chunk.finish_reason:
            self.finish_reason = chunk.finish_reason
        if delta and self.first:
            delta['role'] = 'assistant'
            self.first = False
        return delta

    def verify(self):
        if self.usage is None or self.finish_reason not in {'stop', 'length', 'tool_calls'}:
            raise ValueError('Missing terminal evidence')
        if bool(self.calls) != (self.finish_reason == 'tool_calls'):
            raise ValueError('Incomplete tool calls')
        if self.calls:
            if sorted(self.calls) != list(range(len(self.calls))):
                raise ValueError('Missing tool index')
            for call in self.calls.values():
                if not isinstance(json.loads(call['function']['arguments']), dict):
                    raise ValueError('Invalid function arguments')

    def response(self):
        message = dict(role='assistant', content=''.join(self.content) if self.content else None)
        if self.calls:
            message['tool_calls'] = [self.calls[i] for i in sorted(self.calls)]
        return dict(**self.meta, object='chat.completion', usage={**self.usage, **self.usage_details},
                    choices=[dict(index=0, message=message, finish_reason=self.finish_reason)])

    def event(self, delta=None, *, finish=False, usage=False):
        event = dict(**self.meta, object='chat.completion.chunk', choices=[])
        if usage:
            event['usage'] = {**self.usage, **self.usage_details}
        else:
            event['choices'].append(dict(index=0, delta=delta or {},
                                         finish_reason=self.finish_reason if finish else None))
        return 'data: ' + json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n\n'
