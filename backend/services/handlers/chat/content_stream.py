"""Project streamed save arguments onto the existing text-block delivery channel.

Partial JSON is a display draft only. Execution continues to use the unchanged
complete arguments, validation and checkpointed artifact.
"""
import time
from types import SimpleNamespace
from pydantic_core import from_json
from services.task_execution import content_objects as co
from services.task_execution.content_delivery import MAX_BYTES


def delivery_id(runtime):
    return 'prompt-items:' + str(runtime.turn_id)


def upsert(blocks, block, text='', offsets=None):
    """Update one host-owned delivery without disturbing unrelated text blocks."""
    key = block.get('content_delivery_id')
    if not key or block.get('type') != 'text':
        return None
    index = next((i for i, b in enumerate(blocks) if b.get('content_delivery_id') == key), None)
    replacement = block.get('content_replaces_text')
    if replacement and block['text'].startswith(replacement + '\n\n'):
        intro = next((i for i in range(len(blocks) - 1, -1, -1)
                      if blocks[i].get('type') == 'text' and blocks[i].get('text') == replacement
                      and not blocks[i].get('content_artifact_id') and not blocks[i].get('content_delivery_id')), None)
        if intro is not None:
            start = offsets.get(key) if offsets is not None else None
            old = blocks[index]['text'] if index is not None else ''
            if start is not None and index is not None:
                position = (text.rfind(replacement, 0, start) if intro < index
                            else text.find(replacement, start + len(old)))
            else:
                position = text.rfind(replacement)
            if position >= 0:
                text = text[:position] + text[position + len(replacement):]
                if offsets is not None:
                    for other, offset in offsets.items():
                        if offset > position:
                            offsets[other] = offset - len(replacement)
            blocks.pop(intro)
            index = next((i for i, b in enumerate(blocks) if b.get('content_delivery_id') == key), None)
    if index is None:
        blocks.append(dict(block))
        if offsets is not None:
            offsets[key] = len(text)
        return text + block['text']
    old = blocks[index]['text']
    blocks[index] = dict(block)
    offset = offsets.get(key) if offsets is not None else None
    if offset is None:
        offset = text.rfind(old) if old else len(text)
    if offsets is not None and offset >= 0:
        delta = len(block['text']) - len(old)
        for other, start in offsets.items():
            if other != key and start > offset:
                offsets[other] = start + delta
        offsets[key] = offset
    return text[:offset] + block['text'] + text[offset + len(old):] if offset >= 0 else text + block['text']


class PromptPreview:
    def __init__(self, runtime):
        self.key = delivery_id(runtime)
        self.updated_at = 0.0
        self.text = ''

    async def update(self, calls, blocks, sink, *, force=False):
        now = time.monotonic()
        if not force and now - self.updated_at < 0.1:
            return
        if len(calls) != 1:
            return
        call = next(iter(calls.values()))
        raw = call.get('arguments', '')
        if call.get('name') != co.SAVE or not raw:
            return
        try:
            if len(raw.encode('utf-8')) > MAX_BYTES:
                return
        except UnicodeError:
            return
        self.updated_at = now
        try:
            value = from_json(raw, allow_partial='trailing-strings')
        except ValueError:
            return
        document = value.get('document') if isinstance(value, dict) else None
        if not isinstance(document, dict):
            return
        items = []
        for item in document.get('items', []) if isinstance(document.get('items'), list) else []:
            if not isinstance(item, dict) or not isinstance(item.get('body'), str):
                break
            items.append(SimpleNamespace(title=item.get('title') if isinstance(item.get('title'), str) else '',
                display_prefix=item.get('display_prefix') if isinstance(item.get('display_prefix'), str) else None,
                body=item['body']))
        title = document.get('title') if isinstance(document.get('title'), str) else ''
        prefix = document.get('display_prefix') if isinstance(document.get('display_prefix'), str) else None
        if not title and not prefix and not items:
            return
        text = co.render(SimpleNamespace(title=title, display_prefix=prefix, items=items))
        # A split escape may temporarily omit the trailing string. Keep the last
        # readable draft instead of flashing an older prefix while it completes.
        if text == self.text or self.text.startswith(text):
            return
        try:
            text.encode('utf-8')
        except UnicodeError:
            return
        self.text = text
        block = {'type': 'text', 'text': text, 'content_delivery_id': self.key, 'content_incomplete': True}
        upsert(blocks, block)
        await sink.on_block(block)
