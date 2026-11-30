"""Host-owned block identities, atomic edits and deterministic prompt assembly."""
from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import Field, model_validator

from .contracts import Fact, Key, TaskError

BODY_LIMIT = 32_000
ASSEMBLY_VERSION = 1


class ContentBlock(Fact):
    id: Key | None = None
    title: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=BODY_LIMIT)

    @model_validator(mode='after')
    def nonempty(self):
        if not self.title.strip() or not self.text.strip():
            raise ValueError('CONTENT_BLOCK_EMPTY')
        return self


class BlockOperation(Fact):
    op: Literal['replace', 'add', 'delete', 'move']
    block_id: Key | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    text: str | None = Field(default=None, min_length=1, max_length=BODY_LIMIT)
    before_id: Key | None = None

    @model_validator(mode='after')
    def shape(self):
        fields = self.model_fields_set - {'op'}
        allowed = {'replace': {'block_id', 'title', 'text'},
                   'add': {'title', 'text', 'before_id'},
                   'delete': {'block_id'}, 'move': {'block_id', 'before_id'}}[self.op]
        if not fields <= allowed:
            raise ValueError('CONTENT_BLOCK_OPERATION_FIELDS')
        if self.op == 'add':
            if self.title is None or self.text is None:
                raise ValueError('CONTENT_BLOCK_ADD_REQUIRED')
        elif self.block_id is None:
            raise ValueError('CONTENT_BLOCK_ID_REQUIRED')
        if self.op == 'replace' and not fields.intersection({'title', 'text'}):
            raise ValueError('CONTENT_BLOCK_PATCH_EMPTY')
        if any(getattr(self, key) is None for key in fields - {'before_id'}):
            raise ValueError('CONTENT_BLOCK_PATCH_NULL')
        for key in ('title', 'text'):
            if getattr(self, key) is not None and not getattr(self, key).strip():
                raise ValueError('CONTENT_BLOCK_EMPTY')
        return self


def identity(seed, kind, position):
    return kind + '_' + hashlib.sha256(f'{seed}:{kind}:{position}'.encode()).hexdigest()[:32]


def render_blocks(blocks):
    return '\n\n'.join('## ' + block.title + '\n\n' + block.text for block in blocks)


def render_plan(document, item):
    # Legacy execution text is intentionally not enlarged with display-only prose.
    if not item.blocks:
        return item.body
    text = render_blocks((*document.shared_blocks, *item.blocks))
    if len(text) > BODY_LIMIT:
        raise TaskError('CONTENT_PLAN_TOO_LARGE')
    return text


def block_hash(document, item):
    return hashlib.sha256(render_plan(document, item).encode()).hexdigest()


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
            patch = operation.model_dump(include={'title', 'text'}, exclude_unset=True)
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
                block = ContentBlock(id=identity(seed, 'b', index), title=operation.title, text=operation.text)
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
            'source_kind': 'blocks_v1' if item.blocks else 'legacy_body_v2',
            **({'image_prompt_budget': image_prompt_budget(record.document, item)} if item.blocks else {})}


def recipe_identity(record, indices):
    from .reducer import digest
    return [{'item_index': index, 'plan_id': record.document.items[index - 1].id or identity(record.object_key, 'p', index - 1),
             'recipe_sha256': digest({'text': render_plan(record.document, record.document.items[index - 1]),
                 'materials': [material.model_dump(mode='json', exclude_none=True)
                               for material in record.document.items[index - 1].materials if material.usage == 'input'],
                 'options': record.document.items[index - 1].options})}
            for index in indices]


def image_prompt_budget(document, item, *, mode=None):
    from services.handlers.chat_image_request import default_chat_image_model
    from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
    mode = mode or ('image_to_image' if any(m.usage == 'input' for m in item.materials) else 'text_to_image')
    model = default_chat_image_model(mode)
    limit = IMAGE_MODEL_CONFIGS[model]['max_prompt_length']
    length = len(render_plan(document, item))
    return {'model': model, 'characters': length, 'max_characters': limit, 'fits': length <= limit,
            **({'code': 'CONTENT_IMAGE_PROMPT_TOO_LONG'} if length > limit else {})}
