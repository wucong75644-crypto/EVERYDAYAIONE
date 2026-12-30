"""Normalize KIE JSON or incremental SSE into small desktop completion deltas."""
import json

from services.adapters.types import StreamChunk, ToolCallDelta


class _Output:
    def __init__(self):
        self.finish = None
        self.usage = {}
        self.call_count = 0

    def tokens(self):
        return self.usage.get('input_tokens'), self.usage.get('output_tokens')

    def _finish(self, reason):
        if self.finish or reason not in ('stop', 'length', 'tool_calls'):
            raise ValueError('Invalid KIE finish')
        self.finish = reason

    def _call(self, identity, name, arguments):
        if not isinstance(identity, str) or not isinstance(name, str) or not isinstance(arguments, str):
            raise ValueError('Invalid KIE tool')
        call = ToolCallDelta(self.call_count, identity, name, arguments)
        self.call_count += 1
        return StreamChunk(tool_calls=[call])


class ResponsesOutput(_Output):
    protocol = 'kie.responses'

    def __init__(self):
        super().__init__()
        self.sent_text = False

    def consume(self, event):
        kind = event.get('type')
        if kind == 'response.output_text.delta':
            self.sent_text = True
            yield StreamChunk(content=event['delta'])
            return
        if kind == 'response.completed':
            response = event['response']
        elif kind is None and 'output' in event:
            response = event
        else:
            return
        if response.get('status') != 'completed' or response.get('error'):
            raise ValueError('Incomplete KIE response')
        self.usage = response['usage']
        # Use the authoritative output array once; SSE argument fragments are provisional.
        for item in response['output']:
            if item['type'] == 'function_call':
                yield self._call(item['call_id'], item['name'], item['arguments'])
            elif item['type'] == 'message' and not self.sent_text:
                for part in item['content']:
                    if part['type'] == 'output_text':
                        yield StreamChunk(content=part['text'])
                    elif part['type'] == 'refusal':
                        yield StreamChunk(content=part['refusal'])
        self._finish('tool_calls' if self.call_count else 'stop')


class GeminiOutput(_Output):
    protocol = 'kie.chat'

    def tokens(self):
        return self.usage.get('prompt_tokens'), self.usage.get('completion_tokens')

    def consume(self, event):
        if event.get('usage'):
            self.usage = event['usage']
        choices = event.get('choices', [])
        if not choices:
            return
        choice, = choices
        msg = choice.get('message') or choice.get('delta') or {}
        if msg.get('tool_calls'):
            raise ValueError('Unexpected KIE tool')
        if msg.get('content'):
            yield StreamChunk(content=msg['content'])
        if choice.get('finish_reason'):
            self._finish(choice['finish_reason'])


def _arguments(value):
    if not isinstance(value, dict):
        raise ValueError('Invalid KIE arguments')
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=float)


class ClaudeOutput(_Output):
    protocol = 'kie.messages'

    def __init__(self):
        super().__init__()
        self.blocks = {}
        self.reason = None

    def _completed(self):
        if self.blocks:
            raise ValueError('Incomplete KIE blocks')
        self._finish({'end_turn': 'stop', 'stop_sequence': 'stop', 'tool_use': 'tool_calls',
                      'max_tokens': 'length'}.get(self.reason))

    def consume(self, event):
        kind = event.get('type')
        if kind == 'message' or (kind is None and 'content' in event):
            self.usage = event['usage']
            for block in event['content']:
                if block['type'] == 'text':
                    yield StreamChunk(content=block['text'])
                elif block['type'] == 'tool_use':
                    yield self._call(block['id'], block['name'], _arguments(block['input']))
            self.reason = event['stop_reason']
            self._completed()
        elif kind == 'message_start':
            self.usage.update(event['message']['usage'])
        elif kind == 'content_block_start':
            block, index = event['content_block'], event['index']
            if block['type'] == 'tool_use':
                if index in self.blocks:
                    raise ValueError('Duplicate KIE tool')
                self.blocks[index] = (block, [])
            elif block['type'] == 'text' and block.get('text'):
                yield StreamChunk(content=block['text'])
        elif kind == 'content_block_delta':
            delta = event['delta']
            if delta['type'] == 'text_delta':
                yield StreamChunk(content=delta['text'])
            elif delta['type'] == 'input_json_delta':
                self.blocks[event['index']][1].append(delta['partial_json'])
        elif kind == 'content_block_stop':
            tool = self.blocks.pop(event['index'], None)
            if tool:
                block, fragments = tool
                yield self._call(block['id'], block['name'],
                                 ''.join(fragments) or _arguments(block['input']))
        elif kind == 'message_delta':
            self.usage.update(event.get('usage') or {})
            self.reason = event['delta'].get('stop_reason') or self.reason
        elif kind == 'message_stop':
            self._completed()
