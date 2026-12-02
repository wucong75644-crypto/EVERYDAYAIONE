"""Project streamed save arguments onto the existing text-block delivery channel.

Partial JSON is a display draft only. Execution continues to use the unchanged
complete arguments, validation and checkpointed artifact.
"""
import time
from types import SimpleNamespace
from pydantic_core import from_json
from services.task_execution import content_objects as co
from services.task_execution.content_delivery import MAX_BYTES


def delivery_id(runtime, *, new=False):
    checkpoint = runtime.checkpoint_base
    owner = f'{runtime.task_id}:{runtime.turn_id}'
    current = checkpoint.get('_content_preview_v1') or {}
    committed = (checkpoint.get('_content_response_v1') or {}).get('phase') == 'committed'
    if current.get('owner') != owner or new and committed:
        sequence = current.get('sequence', 0) + 1 if current.get('owner') == owner else 1
        from services.task_execution.content_blocks import authoring_format
        current = {'owner': owner, 'sequence': sequence, 'id': f'content-delivery:{owner}:{sequence}',
                   'text_format': authoring_format()}
        checkpoint['_content_preview_v1'] = current
    return current['id']


def upsert(blocks, block, text='', offsets=None):
    """Update one host-owned delivery without disturbing unrelated text blocks."""
    key = block.get('content_delivery_id')
    if not key or block.get('type') != 'text':
        return None
    index = next((i for i, b in enumerate(blocks) if b.get('content_delivery_id') == key), None)
    if index is not None and blocks[index].get('content_artifact_id') and not block.get('content_artifact_id'):
        return text  # A replayed preview cannot downgrade a committed delivery.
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


def closed_json_tail(raw):
    """A complete operation must end outside strings, even in a partial root."""
    if not raw.rstrip().endswith(('}', ']')):
        return False
    quoted = escaped = False
    for char in raw:
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
    return not quoted


class PromptPreview:
    def __init__(self, runtime):
        self.runtime = runtime
        self.key = delivery_id(runtime, new=True)
        self.text_format = runtime.checkpoint_base['_content_preview_v1'].get('text_format')
        self.updated_at = 0.0
        self.text = ''

    async def update(self, calls, blocks, sink, *, force=False):
        from services.task_execution.save_parameter_repair import read
        if read(self.runtime) is not None:
            return  # Parameter repair is not another visible authoring stream.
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
        if isinstance(value, dict) and isinstance(value.get('text'), str) and not any(
                key in value for key in ('document', 'base', 'message_source')):
            document = {'items': [{'blocks': [{'text': value['text']}]}]}
        if not isinstance(document, dict):
            await self.update_revision(raw, blocks=blocks, sink=sink)
            return
        items = []
        def blocks_view(value):
            return tuple(SimpleNamespace(title=block.get('title', '') if isinstance(block.get('title', ''), str) else '',
                text=block.get('text', '')) for block in value if isinstance(block, dict)
                and isinstance(block.get('text', ''), str)
                and ('text' in block or isinstance(block.get('title'), str)))
        structured = 'shared_blocks' in document or any(isinstance(item, dict) and 'blocks' in item
            for item in (document.get('items', []) if isinstance(document.get('items'), list) else []))
        for item in document.get('items', []) if isinstance(document.get('items'), list) else []:
            if not isinstance(item, dict):
                break
            if structured:
                items.append(SimpleNamespace(title=item.get('title', '') if isinstance(item.get('title', ''), str) else '',
                    blocks=blocks_view(item.get('blocks', []) if isinstance(item.get('blocks'), list) else []),
                    body='', display_prefix=None))
                continue
            if not isinstance(item.get('body'), str):
                break
            items.append(SimpleNamespace(title=item.get('title') if isinstance(item.get('title'), str) else '',
                display_prefix=item.get('display_prefix') if isinstance(item.get('display_prefix'), str) else None,
                body=item['body']))
        title = document.get('title') if isinstance(document.get('title'), str) else ''
        prefix = document.get('display_prefix') if isinstance(document.get('display_prefix'), str) else None
        shared = blocks_view(document.get('shared_blocks', []) if isinstance(document.get('shared_blocks'), list) else [])
        if not title and not prefix and not items and not shared:
            return
        text = co.render(SimpleNamespace(version=3 if structured else 2, title=title, display_prefix=prefix, items=items,
            shared_blocks=shared, text_format=self.text_format if structured else None))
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

    async def update_revision(self, raw, *, blocks, sink):
        from services.task_execution.content_update_wire import native_updates
        from services.task_execution.content_source import state_for
        from services.task_execution.content_revision import check_call
        from services.task_execution.content_blocks import apply_operations, item_view, ContentBlock
        import json
        runtime = self.runtime
        if not closed_json_tail(raw):
            return
        try:
            # Unlike creation text, an operation must contain closed strings
            # before it can alter a preview of an existing verified document.
            args = native_updates(from_json(raw, allow_partial=True))
            value = co.SaveContent.model_validate(args)
            if value.base is None:
                return
            state = state_for(runtime, value.base)
            if state is None or not co.is_current(state, value.base.artifact_id):
                return
            request = getattr(runtime, '_content_source_request', None)
            if check_call(runtime, request, {'id': 'preview-only', 'name': co.SAVE,
                    'arguments': json.dumps(args, ensure_ascii=False)}) is not None:
                return
            value = co.resolve_updates(value, state)
            _, record, _ = co._load_record(state, value.base)
            document = record.document
            items = list(document.items)
            for update in value.updates:
                item = items[update.item_index - 1]
                patch = {}
                if update.item.title is not None:
                    patch['title'] = update.item.title
                if update.item.clear_title:
                    patch['title'] = None
                if update.item.block_ops:
                    original = tuple(ContentBlock.model_validate(b) for b in item_view(record, update.item_index)['blocks'])
                    patch.update(blocks=apply_operations(original, update.item.block_ops, self.key), body='', display_prefix=None)
                items[update.item_index - 1] = item.model_copy(update=patch)
            shared = document.shared_blocks
            if value.shared_block_ops:
                shared = apply_operations(shared, value.shared_block_ops, self.key, allow_empty=True)
            text = co.render(document.model_copy(update={'version': 3, 'items': tuple(items), 'shared_blocks': shared}))
        except (ValueError, KeyError, TypeError, IndexError):
            return
        if self.text == text:
            return
        self.text = text
        block = {'type': 'text', 'text': text, 'content_delivery_id': self.key, 'content_incomplete': True}
        upsert(blocks, block)
        await sink.on_block(block)
