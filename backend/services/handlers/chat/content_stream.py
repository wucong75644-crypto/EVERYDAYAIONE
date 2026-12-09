"""Project streamed save arguments onto the existing text-block delivery channel.

Partial JSON is a display draft only. Execution continues to use the unchanged
complete arguments, validation and checkpointed artifact.
"""
import time
from types import SimpleNamespace
from pydantic_core import from_json
from services.task_execution import content_objects as co
from services.task_execution.content_delivery import MAX_BYTES


def delivery_id(runtime, *, new=False, rotate=False):
    checkpoint = runtime.checkpoint_base
    owner = f'{runtime.task_id}:{runtime.turn_id}'
    current = checkpoint.get('_content_preview_v1') or {}
    committed = (checkpoint.get('_content_response_v1') or {}).get('phase') == 'committed'
    if current.get('owner') != owner or rotate or new and committed:
        sequence = current.get('sequence', 0) + 1 if current.get('owner') == owner else 1
        from services.task_execution.content_blocks import authoring_format
        current = {'owner': owner, 'sequence': sequence, 'id': f'content-delivery:{owner}:{sequence}',
                   'text_format': authoring_format()}
        checkpoint['_content_preview_v1'] = current
    return current['id']


def upsert(blocks, block, text='', offsets=None):
    """Update one host-owned delivery without disturbing unrelated text blocks."""
    key = block.get('content_delivery_id')
    if key and any(b.get('content_replaces_delivery_id') == key for b in blocks):
        return text  # Late/replayed chunks of a superseded, uncommitted draft.
    target = block.get('content_replaces_delivery_id')
    if key and target and block.get('type') == 'text':
        old_index = next((i for i, b in enumerate(blocks) if b.get('content_delivery_id') == target), None)
        if old_index is not None:
            old = blocks[old_index]
            if (old.get('content_artifact_id') or key.rsplit(':', 1)[0] != target.rsplit(':', 1)[0]
                    or not key.rsplit(':', 1)[-1].isdigit() or not target.rsplit(':', 1)[-1].isdigit()
                    or int(key.rsplit(':', 1)[-1]) != int(target.rsplit(':', 1)[-1]) + 1):
                return text
            offset = offsets.get(target) if offsets is not None else None
            if offset is None:
                offset = text.rfind(old['text'])
            if offset < 0:
                return text
            delta = len(block['text']) - len(old['text'])
            blocks[old_index] = dict(block)
            if offsets is not None:
                offsets.pop(target, None)
                for other, start in offsets.items():
                    if start > offset:
                        offsets[other] = start + delta
                offsets[key] = offset
            return text[:offset] + block['text'] + text[offset + len(old['text']):]
    if key and block.get('type') in ('content_text_delta', 'content_delivery_status'):
        existing = next((b for b in blocks if b.get('type') == 'text'
                         and b.get('content_delivery_id') == key), None)
        previous = existing.get('text', '') if existing else ''
        if block['type'] == 'content_delivery_status':
            if existing and len(previous.encode('utf-8')) == block['content_bytes']:
                existing.update({k: v for k, v in block.items()
                                 if k not in ('type', 'content_bytes')})
            return text
        if (existing and existing.get('content_artifact_id')
                or len(previous.encode('utf-8')) != block['content_offset']):
            return text
        return upsert(blocks, {'type': 'text', 'text': previous + block['chunk'],
            'content_delivery_id': key, 'content_append_only': True,
            'content_incomplete': True}, text, offsets)
    if not key or block.get('type') != 'text':
        return None
    index = next((i for i, b in enumerate(blocks) if b.get('content_delivery_id') == key), None)
    if index is not None and blocks[index].get('content_append_only') and not block['text'].startswith(blocks[index]['text']):
        return text
    if index is not None and blocks[index].get('content_artifact_id') and not block.get('content_artifact_id'):
        return text  # A replayed preview cannot downgrade a committed delivery.
    replacement = block.get('content_replaces_text')
    if replacement and replacement in block['text']:
        intro = next((i for i in range(len(blocks) - 1, -1, -1)
                      if blocks[i].get('type') == 'text' and blocks[i].get('text') == replacement
                      and not blocks[i].get('content_artifact_id')
                      and (not blocks[i].get('content_delivery_id') and block['text'].startswith(replacement + '\n\n')
                           or blocks[i].get('content_delivery_id') == key + ':narrative')), None)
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


def append_reply(blocks, text, key, accumulated='', offsets=None):
    previous = next((block['text'] for block in blocks
                     if block.get('content_delivery_id') == key), '')
    block = {'type': 'text', 'text': previous + text, 'content_delivery_id': key,
             'content_incomplete': True, 'content_append_only': True}
    return upsert(blocks, block, accumulated, offsets)


def is_reply_source(runtime, request=None):
    preview = runtime.checkpoint_base.get('_content_preview_v1', {}) if runtime else {}
    if not preview.get('reply_source'):
        return False
    if request is None:
        return True
    from services.task_execution.content_delivery import input_revision
    return preview.get('reply_input_revision') == input_revision(runtime, request)


def reply_text(runtime, request=None):
    if not is_reply_source(runtime, request):
        return ''
    return runtime.checkpoint_base['_content_preview_v1'].get('visible_text', '')


def saved_status(block):
    """Commit only host metadata; the displayed model text is never republished."""
    return {'type': 'content_delivery_status',
            'content_bytes': len(block['text'].encode('utf-8')),
            **{key: block[key] for key in ('content_delivery_id', 'content_artifact_id',
                'content_incomplete', 'content_append_only', 'content_delivery_final') if key in block}}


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



def partial_text(raw, text_format):
    try:
        value = from_json(raw, allow_partial='trailing-strings')
    except ValueError:
        return None
    document = value.get('document') if isinstance(value, dict) else None
    if isinstance(value, dict) and isinstance(value.get('text'), str) and not any(
            key in value for key in ('document', 'base', 'message_source')):
        document = {'items': [{'blocks': [{'text': value['text']}]}]}
    if not isinstance(document, dict):
        return None
    if text_format == 'markdown_complete_v1' and not any(isinstance(item, dict) and 'body' in item
            for item in (document.get('items') if isinstance(document.get('items'), list) else [])):
        # The source stream owns display order. A shared block may arrive after
        # items; artifact rendering intentionally puts it first for reuse.
        texts = []
        def append_texts(rows):
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict) and isinstance(row.get('text'), str) and row['text']:
                    texts.append(row['text'])
        for field, value in document.items():
            if field == 'shared_blocks':
                append_texts(value)
            elif field == 'items' and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        append_texts(item.get('blocks'))
        return '\n\n'.join(texts) if texts else None
    items = []
    def blocks_view(value):
        return tuple(SimpleNamespace(title=block.get('title', '') if isinstance(block.get('title', ''), str) else '',
            text=block.get('text', '')) for block in value if isinstance(block, dict)
            and isinstance(block.get('text', ''), str)
            and ('text' in block or isinstance(block.get('title'), str)))
    structured = (text_format == 'markdown_complete_v1' and not any(isinstance(item, dict) and 'body' in item
        for item in (document.get('items', []) if isinstance(document.get('items'), list) else []))) or 'shared_blocks' in document or any(isinstance(item, dict) and 'blocks' in item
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
    return co.render(SimpleNamespace(version=3 if structured else 2, title=title, display_prefix=prefix, items=items,
        shared_blocks=shared, text_format=text_format if structured else None))

class PromptPreview:
    def __init__(self, runtime):
        self.runtime = runtime
        self.key = delivery_id(runtime, new=True)
        self.text_format = runtime.checkpoint_base['_content_preview_v1'].get('text_format')
        self.updated_at = 0.0
        from services.task_execution.save_parameter_repair import read
        repair = read(runtime)
        self.text = (repair['display_text'] if repair and repair.get('kind') == 'continuation'
                     else runtime.checkpoint_base['_content_preview_v1'].get('visible_text', ''))

    async def update_narrative(self, text, blocks, sink, totals, *, force=False, from_parameters=False):
        """Publish held prose only; the existing save call still owns registration."""
        preview = self.runtime.checkpoint_base['_content_preview_v1']
        field = 'draft_text' if from_parameters else 'narrative_text'
        previous = preview.get(field, '')
        if from_parameters:
            preview['visible_text'] = text
            preview['narrative_from_parameters'] = True
        if not text or text == previous or not from_parameters and not text.startswith(previous):
            return
        now = time.monotonic()
        if previous and not force and now - self.updated_at < 0.1:
            return
        self.updated_at = now
        key = self.key if from_parameters else self.key + ':narrative'
        # Ordinary content and authored save parameters have different owners.
        # Suppress a partial repeat until it either completes or becomes distinct.
        narrative = preview.get('narrative_text', '')
        if from_parameters and text in narrative and narrative != text:
            return
        display_text = text
        if not from_parameters and preview.get('narrative_from_parameters'):
            # Content after the tool stream is another visible segment, never a
            # replacement for the preface or the authored draft.
            key = self.key + ':after'
            display_text = preview.get('narrative_tail', '') + text[len(previous):]
            preview['narrative_tail'] = display_text
        block = {'type': 'text', 'text': display_text, 'content_delivery_id': key,
                 'content_incomplete': from_parameters}
        if from_parameters and narrative and narrative in text:
            block['content_replaces_text'] = narrative
        offsets = preview.setdefault('display_offsets', {})
        totals.text = upsert(blocks, block, totals.text, offsets)
        preview[field] = text
        await sink.on_block(block)

    async def update(self, calls, blocks, sink, *, force=False, narrative_totals=None):
        from services.task_execution.save_parameter_repair import read
        repair = read(self.runtime)
        if repair is not None and repair.get('kind') != 'continuation':
            return  # Metadata repair never authors another visible body.
        now = time.monotonic()
        first_parameters = (narrative_totals is not None
            and not self.runtime.checkpoint_base['_content_preview_v1'].get('narrative_from_parameters'))
        if not force and not first_parameters and now - self.updated_at < 0.1:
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
        if repair is not None:
            try:
                wire = from_json(raw, allow_partial='trailing-strings').get('continuation', {})
                from services.task_execution.save_parameter_repair import preview_arguments
                candidate = preview_arguments(repair, wire)
                if candidate is None:
                    return
                import json
                raw = json.dumps(candidate, ensure_ascii=False)
            except (ValueError, AttributeError):
                return
        try:
            value = from_json(raw, allow_partial='trailing-strings')
        except ValueError:
            return
        text = partial_text(raw, self.text_format)
        if text is None:
            await self.update_revision(raw, blocks=blocks, sink=sink)
            return
        # A split escape may temporarily omit the trailing string. Keep the last
        # readable draft instead of flashing an older prefix while it completes.
        if (text == self.text or self.text.startswith(text)
                or self.text_format == 'markdown_complete_v1' and not text.startswith(self.text)
                or repair is not None and not text.startswith(repair['display_text'])):
            return
        try:
            text.encode('utf-8')
        except UnicodeError:
            return
        previous = self.text
        self.text = text
        if repair is not None:
            from services.task_execution.reducer import digest
            repair.update(display_text=text, display_sha256=digest(text))
        if narrative_totals is not None:
            await self.update_narrative(text, blocks, sink, narrative_totals, force=True, from_parameters=True)
            return
        block = {'type': 'text', 'text': text, 'content_delivery_id': self.key, 'content_incomplete': True}
        if self.text_format == 'markdown_complete_v1':
            block['content_append_only'] = True
            self.runtime.checkpoint_base['_content_preview_v1']['visible_text'] = text
        upsert(blocks, block)
        if self.text_format == 'markdown_complete_v1':
            await sink.on_block({'type': 'content_text_delta', 'content_delivery_id': self.key,
                'content_offset': len(previous.encode('utf-8')), 'chunk': text[len(previous):]})
        else:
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
