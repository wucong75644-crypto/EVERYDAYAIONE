"""Host-owned block identities, atomic edits and deterministic prompt assembly."""
from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .contracts import Fact, Key, TaskError

BODY_LIMIT = 32_000
ASSEMBLY_VERSION = 1
MARKDOWN_FORMAT = 'markdown_complete_v1'


def authoring_format():
    import os
    return MARKDOWN_FORMAT if os.getenv('CONTENT_MARKDOWN_COMPLETE_ENABLED', 'true').lower() in {'true', '1', 'yes'} else None


def format_contract(document):
    complete = getattr(document, 'text_format', None) == MARKDOWN_FORMAT
    return {'version': document.version, 'profile_id': None, 'assembly_version': 2 if complete else 1,
            'text_format': MARKDOWN_FORMAT if complete else 'legacy',
            'model_input_guidance': (
                'title仅用于索引，不改变显示。text包含实际标题及完整Markdown；后台不补标题。'
                '已标注用途的图片方案执行全部input板块；未标注的旧稿先核对原文。purpose=display的板块只供阅读。'
                if complete else '旧稿：title仍由后台拼为标题；text保留原正文，不重复添加已有索引标题。'),
            'read_before_revision': True, 'preserve_omitted_fields': True}



class ContentBlock(Fact):
    id: Key | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=r'\S',
        description='可选的实际章节名称；正文没有章节标题时省略，不为保存新增标题。')
    text: str = Field(min_length=1, max_length=BODY_LIMIT, pattern=r'\S')
    purpose: Literal['display', 'input'] | None = None

    @model_validator(mode='after')
    def nonempty(self):
        if (self.title is not None and not self.title.strip()) or not self.text.strip():
            raise ValueError('CONTENT_BLOCK_EMPTY')
        return self

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.title is None:
            result.pop('title', None)
        if self.purpose is None:
            result.pop('purpose', None)
        return result


class BlockOperation(Fact):
    op: Literal['replace', 'add', 'delete', 'move']
    block_id: Key | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=r'\S')
    text: str | None = Field(default=None, min_length=1, max_length=BODY_LIMIT)
    before_id: Key | None = None
    purpose: Literal['display', 'input'] | None = None
    clear_title: Literal[True] | None = Field(default=None,
        description='仅replace操作清除已有板块标题时填true；省略保留，不与title同时提供。')

    @model_validator(mode='after')
    def shape(self):
        fields = self.model_fields_set - {'op'}
        allowed = {'replace': {'block_id', 'title', 'text', 'clear_title', 'purpose'},
                   'add': {'title', 'text', 'before_id', 'purpose'},
                   'delete': {'block_id'}, 'move': {'block_id', 'before_id'}}[self.op]
        if not fields <= allowed:
            raise ValueError('CONTENT_BLOCK_OPERATION_FIELDS')
        if self.op == 'add':
            if self.text is None:
                raise ValueError('CONTENT_BLOCK_ADD_REQUIRED')
        elif self.block_id is None:
            raise ValueError('CONTENT_BLOCK_ID_REQUIRED')
        if self.clear_title and 'title' in fields:
            raise ValueError('CONTENT_TITLE_CHANGE_CONFLICT')
        if self.op == 'replace' and not fields.intersection({'title', 'text', 'clear_title', 'purpose'}):
            raise ValueError('CONTENT_BLOCK_PATCH_EMPTY')
        if any(getattr(self, key) is None for key in fields - {'before_id'}):
            raise ValueError('CONTENT_BLOCK_PATCH_NULL')
        for key in ('title', 'text'):
            if getattr(self, key) is not None and not getattr(self, key).strip():
                raise ValueError('CONTENT_BLOCK_EMPTY')
        return self

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.clear_title is None:
            result.pop('clear_title', None)
        return result


def identity(seed, kind, position):
    return kind + '_' + hashlib.sha256(f'{seed}:{kind}:{position}'.encode()).hexdigest()[:32]


def render_blocks(blocks, *, text_format=None):
    if text_format == MARKDOWN_FORMAT:
        return '\n\n'.join(block.text for block in blocks)
    # Execution format is stable for historical titled records.
    return '\n\n'.join(('## ' + block.title + '\n\n' if block.title else '') + block.text for block in blocks)


def display_blocks(blocks, level):
    return '\n\n'.join(('#' * level + ' ' + block.title + '\n\n' if block.title else '') + block.text for block in blocks)


IMAGE_BLOCK_GUIDANCE = (
    '方案自身有purpose=input板块时可省略block_ids，后台按存档顺序组装。显式填写时须选中该方案与共享内容的全部且仅限input板块。'
    '方案自身没有input的新格式Markdown稿须在block_ids显式选入提示词、限制及所需共享块。'
    '不选display。旧格式按读取回执执行。')


def has_image_input(blocks):
    # The catalog and native record both need a prompt in the item itself.
    return any((block.get('purpose') if isinstance(block, dict) else block.purpose) == 'input'
               for block in blocks)


def selected_blocks(document, item, block_ids=None):
    blocks = (*document.shared_blocks, *item.blocks)
    if block_ids is None:
        return blocks
    if not block_ids or len(block_ids) != len(set(block_ids)):
        raise TaskError('CONTENT_BLOCK_SELECTION_INVALID')
    known = {block.id for block in blocks}
    if not set(block_ids) <= known:
        raise TaskError('CONTENT_BLOCK_UNAVAILABLE')
    chosen = set(block_ids)
    return tuple(block for block in blocks if block.id in chosen)


def render_plan(document, item, block_ids=None):
    # Legacy body records and their historical hashes remain unchanged.
    if not item.blocks:
        if block_ids is not None:
            raise TaskError('CONTENT_BLOCK_SELECTION_UNSUPPORTED')
        return item.body
    text = render_blocks(selected_blocks(document, item, block_ids),
                         text_format=getattr(document, 'text_format', None))
    if len(text) > BODY_LIMIT:
        raise TaskError('CONTENT_PLAN_TOO_LARGE')
    return text


def block_hash(document, item, block_ids=None):
    return hashlib.sha256(render_plan(document, item, block_ids).encode()).hexdigest()


def apply_operations(blocks, operations, seed, *, allow_empty=False):
    """Work on a copy; callers publish only after every operation validates."""
    result = list(blocks)
    original = {block.id for block in result}
    touched = set()
    for index, operation in enumerate(operations):
        if operation.block_id is not None:
            if operation.block_id in touched:
                raise TaskError('CONTENT_BLOCK_OPERATION_CONFLICT')
            touched.add(operation.block_id)
            position = next((i for i, block in enumerate(result) if block.id == operation.block_id), None)
            if position is None:
                raise TaskError('CONTENT_BLOCK_UNAVAILABLE')
        else:
            position = None
        if operation.op == 'replace':
            patch = operation.model_dump(include={'title', 'text', 'purpose'}, exclude_unset=True)
            if operation.clear_title:
                patch['title'] = None
            result[position] = ContentBlock.model_validate({**result[position].model_dump(), **patch})
        elif operation.op == 'delete':
            result.pop(position)
        else:
            if operation.before_id is not None and operation.before_id not in original:
                raise TaskError('CONTENT_BLOCK_ANCHOR_UNAVAILABLE')
            if operation.op == 'move':
                if operation.before_id == operation.block_id:
                    raise TaskError('CONTENT_BLOCK_OPERATION_CONFLICT')
                block = result.pop(position)
            else:
                block = ContentBlock(id=identity(seed, 'b', index), title=operation.title, text=operation.text, purpose=operation.purpose)
            target = len(result) if operation.before_id is None else next(
                (i for i, existing in enumerate(result) if existing.id == operation.before_id), None)
            if target is None:
                raise TaskError('CONTENT_BLOCK_ANCHOR_UNAVAILABLE')
            result.insert(target, block)
    if not result and not allow_empty:
        raise TaskError('CONTENT_PLAN_EMPTY')
    return tuple(result)


def assign_document(document, seed):
    shared = tuple(block.model_copy(update={'id': block.id or identity(seed, 'sb', i)})
                   for i, block in enumerate(document.shared_blocks))
    items = []
    for i, item in enumerate(document.items):
        if not item.blocks:
            items.append(item)
            continue
        plan_id = item.id or identity(seed, 'p', i)
        blocks = tuple(block.model_copy(update={'id': block.id or identity(plan_id, 'b', j)})
                       for j, block in enumerate(item.blocks))
        items.append(item.model_copy(update={'id': plan_id, 'blocks': blocks}))
    result = document.model_copy(update={'version': 3, 'shared_blocks': shared, 'items': tuple(items)})
    ids = [block.id for block in shared]
    for item in items:
        ids.extend(([item.id] if item.id else []) + [block.id for block in item.blocks])
        render_plan(result, item)
    if len(ids) != len(set(ids)):
        raise TaskError('CONTENT_ID_COLLISION')
    return result


def needs_image_boundary(document, item):
    """Only Markdown drafts could have persisted arbitrary prose in one executable block."""
    return (document.text_format == MARKDOWN_FORMAT and bool(item.blocks)
            and not has_image_input(item.blocks))


def check_image_boundary_repair(document, old, revised, *, preserve_text):
    """Accept a model-authored partition only if it covers the original in order."""
    if not needs_image_boundary(document, old):
        return
    if (not any(block.purpose == 'input' for block in revised.blocks)
            or any(block.purpose is None for block in revised.blocks)):
        raise TaskError('CONTENT_IMAGE_PROMPT_BOUNDARY_REQUIRED')
    if not preserve_text:
        return
    remainder = render_blocks(old.blocks, text_format=MARKDOWN_FORMAT).strip()
    for block in revised.blocks:
        text = block.text.strip()
        if not remainder.startswith(text):
            raise TaskError('CONTENT_IMAGE_PROMPT_ORIGINAL_CHANGED')
        remainder = remainder[len(text):]
        if remainder and not remainder[0].isspace():
            raise TaskError('CONTENT_IMAGE_PROMPT_ORIGINAL_CHANGED')
        remainder = remainder.lstrip()
    if remainder:
        raise TaskError('CONTENT_IMAGE_PROMPT_ORIGINAL_CHANGED')


def item_view(record, index):
    item = record.document.items[index - 1]
    plan_id = item.id or identity(record.object_key, 'p', index - 1)
    blocks = [block.model_dump() for block in item.blocks] if item.blocks else [
        {'id': identity(record.object_key, 'legacy', index), 'title': '原始完整内容',
         'text': '\n\n'.join(v for v in (item.display_prefix, item.body) if v)}]
    return {'id': plan_id, 'item_index': index, 'title': item.title,
            'blocks': blocks,
            'materials': [material.model_dump(mode='json', exclude_none=True) for material in item.materials],
            'options': dict(item.options), 'assembled_body_sha256': block_hash(record.document, item),
            'source_kind': ('markdown_blocks_v1' if getattr(record.document, 'text_format', None) == MARKDOWN_FORMAT else 'blocks_v1') if item.blocks else 'legacy_body_v2',
            **({'image_prompt_budget': image_prompt_budget(record.document, item)} if item.blocks else {})}


def recipe_identity(record, indices):
    from .reducer import digest
    return [{'item_index': index, 'plan_id': record.document.items[index - 1].id or identity(record.object_key, 'p', index - 1),
             'recipe_sha256': digest({'text': render_plan(record.document, record.document.items[index - 1]),
                 'materials': [material.model_dump(mode='json', exclude_none=True)
                               for material in record.document.items[index - 1].materials if material.usage == 'input'],
                 'options': record.document.items[index - 1].options})}
            for index in indices]


def image_prompt_budget(document, item, *, mode=None, block_ids=None):
    from services.handlers.chat_image_request import default_chat_image_model
    from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
    mode = mode or ('image_to_image' if any(m.usage == 'input' for m in item.materials) else 'text_to_image')
    model = default_chat_image_model(mode)
    limit = IMAGE_MODEL_CONFIGS[model]['max_prompt_length']
    if block_ids is None:
        blocks = selected_blocks(document, item)
        if any(block.purpose == 'input' for block in item.blocks):
            block_ids = [block.id for block in blocks if block.purpose == 'input']
    length = len(render_plan(document, item, block_ids)) if block_ids != [] else 0
    return {'model': model, 'characters': length, 'max_characters': limit, 'fits': length <= limit,
            **({'code': 'CONTENT_IMAGE_PROMPT_TOO_LONG'} if length > limit else {})}
