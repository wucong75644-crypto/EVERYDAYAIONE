"""Versioned content in the existing Artifact ledger; one rendered/executable source."""
from __future__ import annotations
import hashlib
import copy
import json
import re
from typing import Annotated, Any, Literal
from uuid import UUID
from pydantic import Field, field_validator, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema
from services.skills.contracts import SkillKey
from .reference_prompt_format import ReferenceSectionPatch, RENDERED_LIMITS
from .contracts import Artifact, Fact, Key, TaskError, MAX_INLINE_TEXT_CHARS
from .item_confirmation import MediaDirective
from .content_blocks import (ContentBlock, BlockOperation, BODY_LIMIT, IMAGE_BLOCK_GUIDANCE,
                             has_image_input, render_blocks, render_plan, block_hash)
from .reducer import digest, register_artifacts, complete_step

SAVE = 'save_task_text'
MIXED_TEXT_GUIDANCE = '聊天说明与保存正文分别展示；开场与document.display_prefix完全相同时后台只展示一次。说明不能代替条目正文，执行只使用所登记条目的body。'
DRAFT_CONFLICT = 'CONTENT_SAVE_DRAFT_CONFLICT'
INVALID_OBJECT = 'CONTENT_OBJECT_INVALID'
ATTACHMENT_USAGE_REQUIRED = 'CONTENT_ATTACHMENT_USAGE_REQUIRED'
PRESENTATION_INCOMPLETE = 'CONTENT_PRESENTATION_INCOMPLETE'
SAVE_FAILED_TEXT = '这次没能保存完整原文，尚未交付方案。请让我重新整理后再执行。'
TAG = 'content.object.v2'
BLOCK_TAG = 'content.object.v3'
PROTOCOL = 'content-objects-v2'
OUTPUT_START = '<content-delivery>'
OUTPUT_END = '</content-delivery>'
OUTPUT_ITEM = '<content-item>'
OUTPUT_BODY = '<content-body>'
OUTPUT_MARKERS = re.compile(
    rf'(?m)^({OUTPUT_START}|{OUTPUT_END}|{OUTPUT_ITEM}|{OUTPUT_BODY})[ \t]*(?:\r?\n|\Z)'
)

class ContentReference(Fact):
    artifact_id: Key
    item_index: int = Field(default=1, strict=True, ge=1, le=100)
    revision: int | None = Field(default=None, strict=True, ge=1)
    plan_id: Key | None = None
    sha256: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        for key in ('revision', 'plan_id'):
            if getattr(self, key) is None:
                result.pop(key, None)
        if self.plan_id and 'item_index' not in self.model_fields_set:
            result.pop('item_index', None)
        return result


class ContentReadReference(ContentReference):
    plan_ids: tuple[Key, ...] | None = Field(default=None, min_length=1, max_length=100)
    block_ids: tuple[Key, ...] | None = Field(default=None, min_length=1, max_length=100)
    all_items: bool = False

    @model_validator(mode='after')
    def selectors(self):
        choices = sum((self.plan_ids is not None, self.block_ids is not None, self.all_items))
        if choices > 1 or choices and ('item_index' in self.model_fields_set or self.plan_id is not None):
            raise ValueError('CONTENT_READ_SELECTION_CONFLICT')
        for values in (self.plan_ids, self.block_ids):
            if values and len(values) != len(set(values)):
                raise ValueError('CONTENT_READ_SELECTION_DUPLICATE')
        return self

class ImageMessageReference(Fact):
    model_config = {**Fact.model_config, 'json_schema_extra': {'x-reference-kind': 'image'}}
    message_id: UUID
    content_index: int = Field(strict=True, ge=0)


class ImageContentReference(ContentReference):
    block_ids: tuple[Key, ...] | None = Field(default=None, min_length=1, max_length=200,
        json_schema_extra={'uniqueItems': True},
        description=IMAGE_BLOCK_GUIDANCE)
    regenerate: str | None = Field(
        default=None, min_length=1, max_length=1000,
        description='仅当用户明确要求重做已完成的条目时填写重做要求。查看、等待或恢复原单时省略。')
    source_image_indices: tuple[Annotated[int, Field(strict=True, ge=1)], ...] | None = Field(
        default=None, min_length=1, max_length=16,
        description='使用所选成果里尚未绑定的原图时，填写 source_images 序号。')
    image_override: tuple['MaterialReference', ...] | None = Field(
        default=None, min_length=1, max_length=16,
        description='复用完整原稿且用户明确指定不同参考图时填写。修改已生成图的内容时，以所选成图为新编辑指令的素材。复制当前图片目录的引用对象；支持image_ref短引用及已核验resource_ref/file_id/asset_id，后台核验权限和版本。')
    without_reference: Literal[True] | None = Field(
        default=None, description='仅当本轮明确不使用方案的候选图片，或图片只作分析时设为 true。')

    @model_serializer(mode='wrap')
    def selection_fields(self, handler):
        result = handler(self)
        if self.block_ids is None:
            result.pop('block_ids', None)
        for key in ('revision', 'plan_id'):
            if getattr(self, key) is None:
                result.pop(key, None)
        if self.plan_id and 'item_index' not in self.model_fields_set:
            result.pop('item_index', None)
        return result

    @model_validator(mode='after')
    def image_choice(self):
        if self.block_ids is not None and len(self.block_ids) != len(set(self.block_ids)):
            raise ValueError('CONTENT_BLOCK_SELECTION_INVALID')
        if 'item_index' not in self.model_fields_set and self.plan_id is None:
            raise ValueError('CONTENT_IMAGE_PLAN_REQUIRED')
        if sum(choice is not None for choice in (
                self.source_image_indices, self.image_override, self.without_reference)) > 1:
            raise ValueError('CONTENT_IMAGE_SELECTION_CONFLICT')
        return self

_MATERIAL_LOCATORS = (
    {'resource_ref': 'string'}, {'file_id': 'string'}, {'asset_id': 'string'},
    {'message_id': 'string', 'content_index': 'integer'},
)
_MATERIAL_LOCATOR_FIELDS = frozenset(key for locator in _MATERIAL_LOCATORS for key in locator)


class MaterialReference(Fact):
    model_config = {**Fact.model_config, 'json_schema_extra': {
        'x-reference-kind': 'image',
        'oneOf': [
            {'required': list(locator), 'properties': {
                key: {'type': locator.get(key, 'null')} for key in sorted(_MATERIAL_LOCATOR_FIELDS)
            }}
            for locator in _MATERIAL_LOCATORS
        ],
    }}
    resource_ref: str | None = Field(default=None,min_length=1)
    file_id: str | None = Field(default=None,min_length=1)
    asset_id: str | None = Field(default=None,min_length=1)
    message_id: str | None = Field(default=None,min_length=1)
    content_index: int | None = Field(default=None,strict=True,ge=0)

    @model_validator(mode='after')
    def identity(self):
        supplied = {key for key in _MATERIAL_LOCATOR_FIELDS if getattr(self, key) is not None}
        if not any(supplied == locator.keys() for locator in _MATERIAL_LOCATORS):
            raise ValueError('CONTENT_MATERIAL_IDENTITY_REQUIRED')
        return self

ImageContentReference.model_rebuild()

MATERIAL_REFERENCE_GUIDANCE = (
    '原样复制系统提供的实际引用。只选 resource_ref、file_id、asset_id 其中一个，'
    '或成对填写 message_id 和 content_index。'
)
MATERIAL_ROLE_GUIDANCE = '用简短自然语言描述素材在任务中的角色，例如“原图配色与构图参考”。'
MATERIAL_USAGE_GUIDANCE = ('只填 input（实际传给执行工具）或 analysis（仅供分析，不传给执行工具）。'
    '图片任务中目标底图和需要借用其视觉特征的参考图都用input，包括风格、颜色、纹理参考；'
    '不能因为某张图不是修改目标就标成analysis。只有不需让执行模型看到、仅用于理解资料的素材才用analysis。')
from .material_binding import GUIDANCE as MATERIAL_BINDING_GUIDANCE

MATERIAL_GUIDANCE = (
    MATERIAL_BINDING_GUIDANCE +
    f'每项素材须填写 reference、role、usage。填写 reference 时，{MATERIAL_REFERENCE_GUIDANCE}'
    f'填写 role 时，{MATERIAL_ROLE_GUIDANCE}usage {MATERIAL_USAGE_GUIDANCE}'
)


class Material(Fact):
    reference: MaterialReference = Field(description=MATERIAL_REFERENCE_GUIDANCE)
    role: str = Field(min_length=1, max_length=200, description=MATERIAL_ROLE_GUIDANCE)
    usage: Literal['input', 'analysis'] = Field(description=MATERIAL_USAGE_GUIDANCE)


class Presentation(Fact):
    display_prefix: str | None = Field(
        default=None, min_length=1, max_length=RENDERED_LIMITS['presentation'],
        description='用户可见的原版 Markdown 前缀，包含本块标题和展示段落；后端只展示一次，不传给执行工具。')

    @model_serializer(mode='wrap')
    def omit_absent_prefix(self, handler):
        result = handler(self)
        if self.display_prefix is None:
            result.pop('display_prefix', None)
        return result


class ContentItem(Presentation):
    id: Key | None = None
    blocks: tuple[ContentBlock, ...] = Field(default=(), max_length=100,
        description='按实际顺序保存本方案全部内容，章节数量与名称由Skill及用户要求决定；无标题段落只填text。')
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=r'\S',
        description='可选的实际方案名称；没有标题时省略，后台用ID定位，不新增方案名。')
    body: str = Field(default='', max_length=BODY_LIMIT, description='旧稿完整原文；新版由后台从blocks组装，不与blocks同时填写。')
    materials: tuple[Material, ...] = Field(default=(), max_length=16,
        description='按用户意图填写实际使用的素材。若选稿后需用原图生成，写稿时逐项绑定原图并标为input。上传或在正文提及不会自动绑定。' + MATERIAL_GUIDANCE)
    options: dict[str, Any] = Field(default_factory=dict,
        description='仅填写已确定的执行规格。缺省由执行工具决定。',
        json_schema_extra={'propertyNames':{'not':{'enum':['prompt','references','source_prompt','content_source','plan_source','chat_input','code']}}})

    @model_validator(mode='after')
    def output_options(self):
        if set(self.options).intersection({'prompt','references','source_prompt','content_source','plan_source','chat_input','code'}):
            raise ValueError('CONTENT_OPTIONS_RESERVED')
        if not self.body.strip() and not self.blocks:
            raise ValueError('CONTENT_BODY_EMPTY')
        if self.body and self.blocks:
            raise ValueError('CONTENT_BODY_BLOCKS_CONFLICT')
        return self

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.display_prefix is None:
            result.pop('display_prefix', None)
        if self.id is None:
            result.pop('id', None)
        if self.title is None:
            result.pop('title', None)
        if 'materials' not in self.model_fields_set and not self.materials:
            result.pop('materials', None)
        if not self.blocks:
            result.pop('blocks', None)
        else:
            result.pop('body', None)
        return result

class ContentDocument(Presentation):
    text_format: Literal['markdown_complete_v1'] | None = None
    version: Literal[2, 3] = 2
    shared_blocks: tuple[ContentBlock, ...] = Field(default=(), max_length=100)
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=r'\S',
        description='可选文档索引名称；没有则省略，不要求创作额外总述或标题。')
    notes: str = Field(default='', max_length=8000)
    items: tuple[ContentItem, ...] = Field(min_length=1, max_length=100,
        description='实际独立方案的有序列表；生成几个就保存几个，不为满足示例新增方案。')

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.display_prefix is None:
            result.pop('display_prefix', None)
        if self.text_format is None:
            result.pop('text_format', None)
        if not self.shared_blocks:
            result.pop('shared_blocks', None)
        if self.title is None:
            result.pop('title', None)
        return result


def is_content_output(text):
    return text.lstrip().startswith(OUTPUT_START)


def _without_boundary_newline(text):
    return text.removesuffix('\r\n') if text.endswith('\r\n') else text.removesuffix('\n')


def _output_heading(text):
    title, _, prefix = _without_boundary_newline(text).partition('\n')
    return {'title': title.strip(), **({'display_prefix': prefix} if prefix.strip() else {})}


def document_from_output(text, *, references=''):
    """Use only the author's explicit boundaries, preserving the body verbatim."""
    parts = OUTPUT_MARKERS.split(text.lstrip())
    if (len(parts) < 9 or parts[:2] != ['', OUTPUT_START] or parts[-2] != OUTPUT_END
            or parts[-1].strip() or (len(parts) - 5) % 4):
        raise TaskError(INVALID_OBJECT)
    items = []
    for i in range(3, len(parts) - 2, 4):
        item, header, body_marker, body = parts[i:i + 4]
        if item != OUTPUT_ITEM or body_marker != OUTPUT_BODY:
            raise TaskError(INVALID_OBJECT)
        items.append({**_output_heading(header), 'body': _without_boundary_newline(body)})
    heading = _output_heading(parts[2])
    if references:
        prefix = heading.get('display_prefix') or f"# {heading['title']}"
        combined = prefix + references
        # The existing activity block also carries every source URL.
        if len(combined) <= 12000:
            heading['display_prefix'] = combined
    return ContentDocument.model_validate({**heading, 'items': items})


def render_unregistered_output(text):
    """Strip recognized control lines from a legacy delivery."""
    cleaned = OUTPUT_MARKERS.sub('', text.lstrip())
    for marker in (OUTPUT_START, OUTPUT_END, OUTPUT_ITEM, OUTPUT_BODY):
        cleaned = cleaned.replace(marker, '')
    return cleaned


class SourceImage(Fact):
    name: str
    reference: MaterialReference


class ContentRecord(Fact):
    version: Literal[2, 3] = 2
    object_key: str
    revision: int = Field(strict=True, ge=1)
    document: ContentDocument
    base_artifact_id: str | None = None
    source_images: tuple[SourceImage, ...] = ()
    presentation_profile: str | None = None
    # Read-only rollback compatibility: already committed records keep their bytes/hash.
    # This opaque historical field grants no validation or execution behavior.
    output_requirements: SkipJsonSchema[tuple[dict[str, Any], ...]] = Field(default=(), exclude=True)
    confirmation_items: tuple[int, ...] = ()
    confirmation_tool: Literal['generate_image', 'generate_video'] | None = None

    @model_validator(mode='after')
    def consistent_structure(self):
        if self.version != self.document.version:
            raise ValueError('CONTENT_RECORD_VERSION_MISMATCH')
        if self.version == 3:
            ids = [block.id for block in self.document.shared_blocks]
            for item in self.document.items:
                if item.blocks or item.id is not None:
                    ids.extend([item.id, *(block.id for block in item.blocks)])
                render_plan(self.document, item)
            if any(key is None for key in ids) or len(ids) != len(set(ids)):
                raise ValueError('CONTENT_ID_COLLISION')
        return self

    @property
    def display_gaps(self):
        try:
            layout = json.loads(self.document.notes)['_chat_display_layout']
            if len(layout) != len(self.document.items) + 1:
                return ()
            return tuple(before + (item.display_prefix or '') + after
                         for (before, after), item in zip(layout[:-1], self.document.items)) + (layout[-1],)
        except (ValueError, KeyError, TypeError):
            return ()



class ContentItemPatch(Presentation):
    block_ops: tuple[BlockOperation, ...] | None = Field(default=None, min_length=1, max_length=100)
    reference_sections: SkipJsonSchema[ReferenceSectionPatch | None] = None
    clear_title: Literal[True] | None = Field(default=None,
        description='仅清除已有方案标题时填true；省略保留原标题，不与title同时提供。')

    @model_serializer(mode='wrap')
    def native_fields(self, handler):
        value = handler(self)
        if self.reference_sections is None:
            value.pop('reference_sections', None)
        if self.block_ops is None:
            value.pop('block_ops', None)
        if self.clear_title is None:
            value.pop('clear_title', None)
        return value
    title: str | None = Field(default=None,min_length=1,max_length=300,pattern=r'\S')
    body: str | None = Field(default=None,min_length=1,max_length=RENDERED_LIMITS['prompt'],description='修改后的完整最终原文；替换该条原文，不附加旧版本的文字。')
    materials: tuple[Material,...] | None = Field(default=None,max_length=16,description='仅用户要求改变执行素材时提供；否则省略，由后台保留原引用，不重新填写。')
    options: dict[str,Any] | None = Field(default=None,description='仅修改输出规格时提供；否则省略，由后台保留原规格。')

    @model_validator(mode='after')
    def changes(self):
        if self.clear_title and 'title' in self.model_fields_set:
            raise ValueError('CONTENT_TITLE_CHANGE_CONFLICT')
        if not self.model_fields_set or any(getattr(self,key) is None for key in self.model_fields_set):
            raise ValueError('CONTENT_PATCH_EMPTY_OR_NULL')
        return self

class ItemUpdate(Fact):
    model_config = {**Fact.model_config, 'json_schema_extra': {'anyOf': [
        {'required': ['item_index'], 'properties': {'item_index': {'type': 'integer'}}},
        {'required': ['plan_id'], 'properties': {'plan_id': {'type': 'string'}}}]}}
    item_index: int | None = Field(default=None, strict=True, ge=1, le=100)
    plan_id: Key | None = None
    item: ContentItemPatch

    @model_validator(mode='after')
    def target(self):
        if self.item_index is None and self.plan_id is None:
            raise ValueError('CONTENT_UPDATE_TARGET_REQUIRED')
        return self

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.plan_id is None:
            result.pop('plan_id', None)
        return result

class MessageItem(Fact):
    title: str = Field(min_length=1, max_length=300)
    first_line: int = Field(strict=True, ge=1)
    last_line: int = Field(strict=True, ge=1)


class MessageContentSource(Fact):
    message_id: UUID
    content_index: int | None = Field(default=None, strict=True, ge=0)
    title: str = Field(default='对话方案', min_length=1, max_length=300)
    items: tuple[MessageItem, ...] = Field(default=(), max_length=100)
    source_image_indices: tuple[Annotated[int, Field(strict=True, ge=1)], ...] | None = Field(
        default=None, min_length=1, max_length=16,
        description='整组明确沿用原稿所关联的原图时填原图序号。只分析素材时省略。')


class SaveContent(Fact):
    # Projected only for a fresh draft with multiple authorized methods.
    method_skill_id: SkipJsonSchema[SkillKey | None] = None
    model_config = {**Fact.model_config, 'json_schema_extra': {'oneOf': [
        {'required': ['document']}, {'required': ['base', 'updates']}, {'required': ['message_source']},
    ]}}
    text: str | None = Field(default=None, min_length=1, max_length=BODY_LIMIT,
        description='单段完整Markdown正文，与document/base/message_source互斥；没有标题不补标题。')
    document: ContentDocument | None = None
    base: ContentReference | None = Field(default=None, description='修订已有稿件时，原样复制读取回执中的content_source；与updates一起填写，不与document或message_source混用。')
    message_source: MessageContentSource | None = None
    updates: tuple[ItemUpdate, ...] = Field(default=(), max_length=100, description='仅列用户选定且需要修改的条目。item_index沿用原编号；item仅填写变化字段，body若提供必须是完整修订正文。未列条目及省略字段由后台保留；options若提供则须保留原有未改选项。')
    shared_block_ops: tuple[BlockOperation, ...] | None = Field(default=None, min_length=1, max_length=100)
    delivery_complete: bool = Field(default=True, description='本轮文字已完整交付时为true。仍需继续保存其他稿件时为false；这只控制文字交付结束，不授权图片或其他执行。')
    continue_execution: bool = Field(default=False, description='仅在本轮还要求实际执行时设为 true。保存成功后仍需调用目标工具。')
    confirmation: MediaDirective | None = Field(
        default=None, description='仅当用户或已选方法明确设置后续确认条件时填写tool、wait_for或wait_all。不是审批开关，不能填approved来批准刚写出的稿件。普通方案不新增确认。')
    # Internal image saves and historical call fingerprints only.
    new_content: SkipJsonSchema[Literal[True] | None] = None
    show_content: bool | None = Field(default=None, description=(
        '仅在用户同时要求交付文字且继续执行时设为true；只要求执行时省略，输入在后台登记。'))

    @model_serializer(mode='wrap')
    def stored_fields(self, handler):
        result = handler(self)
        if self.method_skill_id is None:
            result.pop('method_skill_id', None)  # Preserve historical call fingerprints.
        if self.text is None:
            result.pop('text', None)
        if self.shared_block_ops is None:
            result.pop('shared_block_ops', None)
        return result

    @model_validator(mode='before')
    @classmethod
    def normalize_text(cls, value):
        if isinstance(value, dict) and 'text' in value:
            if any(value.get(key) is not None for key in ('document', 'base', 'message_source')):
                raise ValueError('CONTENT_SAVE_FORM_INVALID')
            text = value['text']
            if not isinstance(text, str) or not text.strip() or len(text) > BODY_LIMIT:
                raise ValueError('CONTENT_BODY_EMPTY')
            return {**{k: v for k, v in value.items() if k != 'text'},
                    'document': {'items': [{'blocks': [{'text': text}]}]}}
        return value

    @field_validator('document', 'base', mode='before')
    @classmethod
    def decode_serialized_object(cls, value):
        if isinstance(value, str) and value.lstrip().startswith('{'):
            return json.loads(value)
        return value

    @model_validator(mode='after')
    def choice(self):
        if self.confirmation is not None and (self.confirmation.approved or self.confirmation.confirmation_only):
            raise ValueError('CONTENT_CONFIRMATION_EXISTING_ITEM_REQUIRED')
        if (sum(value is not None for value in (self.document, self.base, self.message_source)) != 1
                or self.base is None and (self.updates or self.shared_block_ops)
                or self.base is not None and not (self.updates or self.shared_block_ops)):
            raise ValueError('CONTENT_SAVE_FORM_INVALID')
        if self.message_source is not None and (not self.continue_execution or self.show_content):
            raise ValueError('CONTENT_MESSAGE_SOURCE_REQUIRES_EXECUTION')
        if self.method_skill_id is not None and self.document is None:
            raise ValueError('CONTENT_METHOD_REBIND_FORBIDDEN')
        if self.new_content is not None and (self.document is None or not self.continue_execution):
            raise ValueError('CONTENT_NEW_SOURCE_INVALID')
        return self

def revision_examples(require_presentation=True):
    # Illustrative references only; the model must copy the real read receipt.
    patch = {'base': {'artifact_id': 'content-example', 'item_index': 3},
             'updates': [{'item_index': 3, 'item': {
                 'body': '## 完整生图提示词\n参考用户所选原图制作绿叶封面，保留本子外形与原图构图。正方形，2K。\n\n## 负面提示词\n禁止改变本子结构、装订方式与数量，禁止添加水印。',
                 'display_prefix': '## 方案三：绿叶封面\n\n### 方案内容\n米白封面中央绘制三片细长绿叶，左上安排浅灰小字Spring，右下保留留白。\n\n### 视觉设定\n低饱和浅绿与米白配色，细线平面印刷，柔和自然光，正方形1:1，2K。\n\n### 参考图使用方式\n以原图作为产品结构参考，保持本子外形、扣带、缝线、斜置角度和布面背景，仅替换封面图案。',
                 'options': {'aspect_ratio': '1:1', 'resolution': '2K', 'output_format': 'png'}}}],
             'continue_execution': False}
    if not require_presentation:
        patch['updates'][0]['item'] = {'body': '春季新品将于周五上午十点发布。活动持续三天，具体商品和价格以活动页面为准。'}
    return [patch, {**patch, 'continue_execution': True}]


def revision_usage(require_presentation=True):
    from .content_block_contract import guidance
    return guidance() + ' 示例身份仅说明结构，必须复制真实读取回执的方案和板块ID，不能使用示例代替原稿。'


REVISION_USAGE = revision_usage()


def creation_examples(require_presentation=False):
    item = {'title': '方案一：绿叶封面', 'body': '参考用户所选原图制作绿叶封面，保留本子外形。',
            'options': {'aspect_ratio': '1:1', 'resolution': '2K'}}
    document = {'title': '绿叶封面方案', 'items': [item]}
    if require_presentation:
        item.update(revision_examples(True)[0]['updates'][0]['item'])
        item['display_prefix'] = item['display_prefix'].replace('方案三', '方案一')
        document['display_prefix'] = ('# 参考图判断\n\n- 识别模式：产品摄影参考图\n'
            '- 判断依据：可见本子厚度、透视及布面背景\n- 原图宽高比：以实际素材元数据为准\n'
            '- 原图画布方向：以实际素材元数据为准\n- 最终输出类型：产品摄影展示图\n'
            '- 统一保留内容：本子结构、扣带与拍摄关系\n- 统一替换内容：封面图案\n\n---')
    return [{'document': document, 'confirmation': {'tool': 'generate_image', 'wait_for': [1]},
             'continue_execution': False}]


def save_parameters(*, require_presentation=False):
    parameters = SaveContent.model_json_schema()
    parameters['x-content-profile'] = 'reference-prompts-v1' if require_presentation else 'ordinary'
    patch = parameters['$defs']['ContentItemPatch']
    patch['minProperties'] = 1
    for field in patch['properties'].values():
        if 'anyOf' in field:
            alternatives = [v for v in field['anyOf'] if v.get('type') != 'null']
            field['anyOf'] = alternatives
            field.pop('default', None)
    parameters['allOf'] = [
        {'if': {'required': ['base']}, 'then': {'properties': {'updates': {'minItems': 1}}},
         'else': {'properties': {'updates': {'maxItems': 0}}}},
        {'if': {'required': ['message_source']}, 'then': {
            'required': ['continue_execution'], 'properties': {
                'continue_execution': {'const': True}, 'show_content': {'enum': [False, None]}}}},
    ]
    # SaveContent.choice already forbids approving existing items here. Mirror
    # that rule in the shared directive's model-visible save-only projection.
    approval = parameters['$defs']['MediaDirective']['properties']['approved']
    approval.update(const=[], description='本保存工具不接受条目批准，省略或空数组；本次批准由真实用户请求及后台决策绑定。')
    directive = parameters['$defs']['MediaDirective']
    directive['properties']['confirmation_only']['const'] = False
    for field in ('wait_for', 'approved'):
        directive['properties'][field]['uniqueItems'] = True
    directive['allOf'] = [{'if': {'anyOf': [
        {'required': ['wait_all'], 'properties': {'wait_all': {'const': True}}},
        {'required': ['wait_for'], 'properties': {'wait_for': {'minItems': 1}}},
        {'required': ['approved'], 'properties': {'approved': {'minItems': 1}}},
    ]}, 'then': {'required': ['tool'], 'properties': {'tool': {'type': 'string'}}}}]
    # Advertise each selector as an object. The oneOf controls the selector choice.
    parameters['properties']['document'] = parameters['$defs'][ContentDocument.__name__]
    parameters['properties']['base'] = {**selection_parameters(),
        'description': SaveContent.model_fields['base'].description}
    parameters['properties']['message_source'] = parameters['$defs'][MessageContentSource.__name__]
    del parameters['$defs'][ContentReference.__name__]
    if require_presentation:
        from services.handlers.image_size_requirements import image_draft_options_schema

        for name in ('ContentItem', 'ContentItemPatch'):
            parameters['$defs'][name]['properties']['options'] = image_draft_options_schema()
        for name in ('ContentDocument', 'ContentItem'):
            shape = parameters['$defs'][name]
            shape.setdefault('required', []).append('display_prefix')
            prefix = shape['properties']['display_prefix']
            shape['properties']['display_prefix'] = {
                **next(branch for branch in prefix['anyOf'] if branch['type'] == 'string'),
                'description': prefix['description'],
            }
    return parameters


def selection_parameters(model=ContentReference):
    parameters = model.model_json_schema()
    del parameters['properties']['sha256']
    if model is ImageContentReference:
        parameters['anyOf'] = [{'required': ['item_index']}, {'required': ['plan_id'],
            'properties': {'plan_id': {'type': 'string'}}}]
        definitions = parameters.pop('$defs')
        array = next(option for option in parameters['properties']['image_override']['anyOf']
                     if option['type'] == 'array')
        array['items'] = definitions[MaterialReference.__name__]
    return parameters


def image_call_guidance(*, inline):
    saved = (
        '执行无需确认的选定方案只传content_source，复制对应目录引用。顶层和content_source内均不允许options。'
        '原稿已有规格时以原稿为准，未指定的新创作默认1K。用户未修改该条内容或规格时无需重新保存。仅改规格时先读取原options，'
        '用save_task_text的base和updates只改options，保留全部未改规格、板块和素材，再用新回执的content_source执行。'
    )
    if not inline:
        return saved
    return saved + (
        '仅创作全新单图时只传draft，完整要求填draft.body或非空draft.blocks，二选一。'
        '明确的输出规格填draft.options。draft与content_source互斥，不能混传。'
    )


IMAGE_REVISION_DETAILS = (
    IMAGE_BLOCK_GUIDANCE +
    '改内容时先读取所改板块，按稳定plan_id和block_id提交block_ops，提交成功后执行新回执。'
    '默认规格解析不算改稿。参数不重复写入板块text。确认和执行权限以真实用户请求及后台账本为准。')
IMAGE_REVISION_GUIDANCE = image_call_guidance(inline=False) + IMAGE_REVISION_DETAILS



# Native v2 replay contract only; current model tools always use save_schema().
SCHEMA = {'type': 'function', 'function': {'name': SAVE,
    'description': '保存或修订结构化稿件。新写分条方案、提示词或脚本可直接回复编号标题与完整正文，后台自动登记，无需重复保存。'
        '明确结构化保存时提交document，每条写title和body，页面展示原文。整组优先一次保存；分次交付时前几次delivery_complete=false，最后一次才为true，不能用continue_execution表示继续写稿。'
        '用户要求部分或全部条目等后续确认再执行时，必须结构化保存整组，用confirmation指定tool及wait_for或wait_all，保留编号。'
        '同轮要求立即执行其他项时continue_execution=true；不把等待条件变成已批准，不给普通写作新增确认。'
        + MIXED_TEXT_GUIDANCE + '普通问答直接回复。'
        '只执行已有成果时，直接将目录条目的content_source交给目标工具。未登记的分条正文用message_source指定原回复消息，后台定位整组原文；continue_execution=true。'
        '仅后台无法识别边界时才按已核实的完整行范围指定条目。'
        '用户明确修改一张成图时，可用document编写新的编辑指令，在materials绑定这张图。只修订历史文字用base和updates。'
        'body包含最终要求和限制；按用户或方法要求交付的可见结构放display_prefix，内部说明放notes。document.items[].materials记录每个条目用于执行或分析的素材，顶层没有materials；options仅记已确定执行规格。'
        '修订既有条目时，base使用该条目的content_source，updates每项为{item_index,item:{body:完整修订正文}}。后台绑定版本并保留未改条目、素材和规格。'
        '本轮还要求执行时设continue_execution=true，再调用目标工具。有当前上传图片时，在document.items[].materials中绑定所用图片。还要求看文字时设show_content=true。'
        + revision_usage(False),
    'parameters': save_parameters()}}


def offer_draft_method(runtime, function):
    """Offer a selection only for authoring, never for a repair or revision."""
    from .direct_loop import active_image_methods
    parameters = function['parameters']
    fields = parameters['properties']
    if 'method_skill_id' in fields:
        return True
    if 'document' not in fields and 'text' not in fields:
        return False
    methods = active_image_methods(runtime)
    if len(methods) < 2:
        return False
    choices = sorted(methods)
    profiles = '、'.join(f'{key} ({methods[key][0]})' for key in choices)
    function['description'] = (
        '多个方法已加载。提交新稿时，在顶层填写 method_skill_id，按用户要求选择本稿采用的方法，'
        '可同时参考其他方法。修改原稿或引用原文时省略。可选方法：' + profiles + '。\n'
        + '可供后续生成的分稿，每稿至少有一个完整指令板块 purpose=input；包括带标题的板块也逐块标用途。'
        '仅供用户阅读的板块用 purpose=display。材料的 usage 与板块的 purpose 分别填写。'
        + function.get('description', ''))
    fields['method_skill_id'] = {
        'type': 'string', 'enum': choices,
        'description': '新稿必填，从当前方法中选一个作为本稿执行依据。修订或引用原文时省略。'}
    if 'base' in fields or 'message_source' in fields:
        parameters.setdefault('allOf', []).append({
            'if': {'anyOf': [{'required': [key]} for key in ('text', 'document') if key in fields]},
            'then': {'required': ['method_skill_id']},
            'else': {'not': {'required': ['method_skill_id']}}})
    else:
        parameters.setdefault('required', []).append('method_skill_id')
    # Examples of new drafts must never silently nominate a default method.
    parameters.pop('examples', None)
    return True


def save_schema(runtime):
    from .content_block_contract import save_schema as unified_schema
    schema = unified_schema()
    offer_draft_method(runtime, schema['function'])
    return schema


def objects(state):
    if state is None: return []
    committed = {a for result in state.results for a in result.artifact_ids}
    return [a for a in state.artifacts if {TAG, BLOCK_TAG}.intersection(a.validations) and a.id in committed]


def _load_record(state, reference):
    reference = ContentReference.model_validate(reference)
    artifact = next((a for a in objects(state) if a.id == reference.artifact_id), None)
    if artifact is None or (reference.sha256 is not None and artifact.sha256 != reference.sha256):
        raise TaskError('CONTENT_OBJECT_UNAVAILABLE_OR_CHANGED')
    if hashlib.sha256(artifact.inline_text.encode()).hexdigest() != artifact.sha256:
        raise TaskError('CONTENT_OBJECT_CHANGED')
    record = ContentRecord.model_validate_json(artifact.inline_text)
    if reference.revision is not None and record.revision != reference.revision:
        raise TaskError('CONTENT_BASE_VERSION_CHANGED')
    if reference.plan_id:
        index = plan_index(record.document, reference.plan_id, record.object_key)
        if 'item_index' in reference.model_fields_set and reference.item_index != index:
            raise TaskError('CONTENT_PLAN_SELECTION_CONFLICT')
        return artifact, record, record.document.items[index - 1]
    if reference.item_index > len(record.document.items): raise TaskError('CONTENT_ITEM_UNAVAILABLE')
    return artifact, record, record.document.items[reference.item_index-1]


def plan_index(document, plan_id, object_key):
    from .content_blocks import identity
    for index, item in enumerate(document.items, 1):
        if (item.id or identity(object_key, 'p', index - 1)) == plan_id:
            return index
    raise TaskError('CONTENT_PLAN_UNAVAILABLE')


def resolve_updates(value, state):
    if value.base is None or not any(update.plan_id for update in value.updates):
        return value
    _, record, _ = _load_record(state, value.base)
    updates = []
    for update in value.updates:
        if update.plan_id:
            index = plan_index(record.document, update.plan_id, record.object_key)
            if update.item_index is not None and update.item_index != index:
                raise TaskError('CONTENT_PLAN_SELECTION_CONFLICT')
            update = update.model_copy(update={'item_index': index})
        updates.append(update)
    return value.model_copy(update={'updates': tuple(updates)})


def load(state, reference):
    artifact, record, item = _load_record(state, reference)
    return artifact, record.document, item


def content_image_receipts(state):
    if state is None:
        return {}
    operations = {operation.step_id: operation for operation in state.operations}
    completed = {result.step_id for result in state.results}
    receipts = {}
    for artifact in state.artifacts:
        if 'image.direct.recipe' not in artifact.validations:
            continue
        operation = operations.get(artifact.step_id)
        status = 'completed' if artifact.step_id in completed else operation.status if operation else None
        if status not in {'accepted', 'completed', 'uncertain', 'reserved'}:
            continue
        recipe = json.loads(artifact.inline_text)['normalized']
        proof = (recipe.get('source_prompt') or {}).get('content_object')
        if proof is None or proof['source'].get('image_override'):
            continue
        source = proof['source']
        key = (source['artifact_id'], source['item_index'])
        receipt = {'status': status, 'selection': source, 'specs': {name: recipe[name] for name in (
            'aspect_ratio', 'resolution', 'output_format') if name in recipe}}
        if operation and operation.receipt_ref and operation.receipt_ref.startswith('task:'):
            receipt['image_task_id'] = operation.receipt_ref.removeprefix('task:')
        receipts[key] = receipt
    # An unchanged slot keeps its receipt across revisions of other slots.
    documents = {}
    for artifact in objects(state):
        record = ContentRecord.model_validate_json(artifact.inline_text)
        prior = documents.get(record.base_artifact_id)
        if prior:
            for index, (old, new) in enumerate(zip(prior.items, record.document.items), 1):
                previous = receipts.get((record.base_artifact_id, index))
                unchanged = old == new and prior.shared_blocks == record.document.shared_blocks
                if previous and prior.text_format == record.document.text_format == 'markdown_complete_v1':
                    try:
                        selected = previous['selection'].get('block_ids')
                        if any(block.purpose == 'input' for block in new.blocks):
                            from .content_blocks import selected_blocks
                            input_ids = {block.id for block in selected_blocks(record.document, new) if block.purpose == 'input'}
                            if set(selected or ()) != input_ids:
                                continue  # The prior receipt remains attached to the historical recipe.
                        unchanged = (old.materials == new.materials and old.options == new.options
                            and render_plan(prior, old, selected) == render_plan(record.document, new, selected))
                    except TaskError:
                        unchanged = False  # A selected block was deleted; keep only the old receipt.
                if previous and unchanged:
                    receipts.setdefault((artifact.id, index), previous)
        documents[artifact.id] = record.document
    return receipts


def repeat_image_reference(state, reference):
    """Reuse the verified original choice when a repeat omits the reference options."""
    material_fields = ('source_image_indices', 'without_reference', 'image_override')
    receipt = content_image_receipts(state).get((reference['artifact_id'], reference['item_index']))
    if receipt is None:
        return reference
    result = dict(reference)
    if result.get('block_ids') is None and receipt['selection'].get('block_ids') is not None:
        result['block_ids'] = receipt['selection']['block_ids']
    if not any(reference.get(field) is not None for field in material_fields):
        result.update({field: receipt['selection'][field] for field in material_fields if field in receipt['selection']})
    return result


def with_item_sources(row):
    """Project actionable references without changing stored records or history rows."""
    return {**row, 'items': [
        {**item, 'content_source': {'artifact_id': row['artifact_id'], 'item_index': item['item_index']}}
        for item in row['items']
    ]}


def catalog(state, *, for_model=False, include_image_markers=False):
    receipts = content_image_receipts(state) if for_model else {}
    latest = {}
    documents = {}
    for artifact in objects(state):
        record = ContentRecord.model_validate_json(artifact.inline_text)
        documents[artifact.id] = record.document
        previous = latest.get(record.object_key)
        if previous is None or record.revision > previous[1].revision:
            latest[record.object_key] = (artifact,record)
    rows = []
    for artifact, record in latest.values():
        base = documents.get(record.base_artifact_id)
        items = []
        for index, item in enumerate(record.document.items, 1):
            entry = {'item_index': index, 'title': item.title or f'第{index}项', 'options': item.options}
            from .content_blocks import item_view
            view = item_view(record, index)
            if item.blocks:
                entry['image_prompt_budget'] = view['image_prompt_budget']
            entry.update(plan_id=view['id'], blocks=[{'block_id': block['id'], 'title': block.get('title') or f'第{position}板块',
                **({'purpose': block['purpose']} if block.get('purpose') is not None else {})}
                for position, block in enumerate(view['blocks'], 1)])
            if index in record.confirmation_items:
                entry['awaiting_confirmation'] = True
            if for_model:
                entry['has_bound_inputs'] = any(material.usage == 'input' for material in item.materials)
                entry['materials'] = [m.model_dump(mode='json', exclude_none=True) for m in item.materials[:4]]
                if len(item.materials) > 4:
                    entry['materials_count'] = len(item.materials)
                    entry['materials_read_required'] = True
                if base and index <= len(base.items) and (item != base.items[index - 1]
                        or record.document.shared_blocks != base.shared_blocks):
                    entry['changed_in_revision'] = record.revision
                receipt = receipts.get((artifact.id, index))
                if receipt:
                    entry['image_status'] = receipt['status']
                    if receipt.get('image_task_id'):
                        entry['image_task_id'] = receipt['image_task_id']
            else:
                entry['body_sha256'] = block_hash(record.document, item)
                entry['materials'] = [material.model_dump(mode='json', exclude_none=True) for material in item.materials]
            items.append(entry)
        row = {'artifact_id': artifact.id, 'object_key': record.object_key,
               'revision': record.revision, 'title': record.document.title or '已保存内容', 'items': items}
        if record.document.version == 3:
            from .content_blocks import format_contract
            row['assembly_version'] = format_contract(record.document)['assembly_version']
            row['format_contract'] = format_contract(record.document)
            row['shared_blocks'] = [{'block_id': b.id, 'title': b.title,
                **({'purpose': b.purpose} if b.purpose is not None else {})} for b in record.document.shared_blocks]
        if base:
            row['affected_plan_ids'] = [item_view(record, index)['id'] for index, item in enumerate(record.document.items, 1)
                if index > len(base.items) or item != base.items[index - 1]
                or record.document.shared_blocks != base.shared_blocks]
        if for_model and record.confirmation_tool:
            row['confirmation_tool'] = record.confirmation_tool
        if not for_model:
            row['sha256'] = artifact.sha256
        if record.source_images and (not for_model or any(not item['has_bound_inputs'] for item in items)):
            row['source_images'] = [{'index': index, 'name': image.name}
                                    for index, image in enumerate(record.source_images, 1)]
        if include_image_markers and record.source_images:
            row['uploads'] = [{'name': image.name, 'reference': image.reference.model_dump(
                mode='json', include={'message_id', 'content_index'})}
                for image in record.source_images if image.reference.message_id]
        rows.append(with_item_sources(row) if for_model else row)
    return rows

def is_current(state, artifact_id):
    return any(row['artifact_id'] == artifact_id for row in catalog(state, for_model=True))


def has_selectable_source_images(state):
    return any(row.get('source_images') for row in catalog(state, for_model=True))


def has_complete_prompt_bodies(document):
    """Each independently executable prompt is authored in one complete body."""
    if document.version == 3:
        return True
    try:
        notes = json.loads(document.notes or '{}')
        return notes.get('_chat_prompt_items') is True
    except (ValueError, AttributeError):
        return False


def render(document, gaps=()):
    if getattr(document, 'version', 2) == 3:
        from .content_blocks import display_blocks
        parts = []
        from .content_blocks import MARKDOWN_FORMAT
        if getattr(document, 'text_format', None) == MARKDOWN_FORMAT:
            return '\n\n'.join(block.text for block in (*document.shared_blocks,
                *(block for item in document.items for block in item.blocks)))
        if document.shared_blocks:
            parts.append(display_blocks(document.shared_blocks, 1))
        for item in document.items:
            if item.title:
                parts.append('# ' + item.title)
            parts.append(display_blocks(item.blocks, 2 if item.title else 1) if item.blocks else
                         '\n\n'.join(v for v in (item.display_prefix, item.body) if v))
        return '\n\n'.join(parts)
    if gaps and len(gaps) == len(document.items) + 1:
        return gaps[0] + ''.join(item.body + gap for item, gap in zip(document.items, gaps[1:]))
    parts = [document.display_prefix] if document.display_prefix else ([f'# {document.title}'] if document.title else [])
    for i, item in enumerate(document.items, 1):
        heading = item.display_prefix or (f'## {i}. {item.title}' if item.title else None)
        if heading:
            parts.append(heading)
        parts.append(item.body)
    return '\n\n'.join(parts)


def matches_visible_prefix(value, text):
    """Only an explicit, byte-identical display prefix can accompany a save.

    Nonempty text alone says nothing about whether the requested body was shown.
    Never silently replace a different visible draft with tool arguments.
    """
    return bool(text and value.document is not None and value.document.display_prefix
                and text == value.document.display_prefix)


def retry_pending(messages):
    """Recognize a failed draft registration in the current user turn."""
    tool_results = {}
    for message in reversed(messages):
        role = message.get('role')
        if role == 'user':
            break
        if role == 'tool':
            tool_results[message.get('tool_call_id')] = message.get('content')
        if role == 'assistant':
            for call in message.get('tool_calls') or ():
                if call.get('function', {}).get('name') == SAVE and call['id'] in tool_results:
                    try:
                        result = json.loads(tool_results[call['id']])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(result, dict):
                        if result.get('ok') is True:
                            return False
                        if result.get('ok') is False:
                            return True
    return False



def save_repair_exhausted(messages, runtime=None, request=None):
    """Bound failed saves for one user input, including mixed errors and reads."""
    from .request_window import input_revision
    # Archive/summary may replace receipts. Store only ids and the existing stop
    # decision for this input, never save bodies or error details.
    key = '_content_repair_budget_v1'
    base = getattr(runtime, 'checkpoint_base', {})
    prior = base.get(key, {})
    revision = input_revision(runtime, request) if runtime is not None else None
    start = next((i + 1 for i in range(len(messages)-1, -1, -1)
                  if messages[i].get('role') == 'user'), 0)
    if prior.get('input_revision') != revision:
        base.pop(key, None)
        prior = {}
    cursor = prior.get('last_id')
    if cursor is not None:
        start = next((i+1 for i in range(len(messages)-1, start-1, -1)
                      if messages[i].get('role') == 'tool' and messages[i].get('tool_call_id') == cursor), start)
    failed = set(prior.get('failed', ()))
    exhausted = prior.get('exhausted', False)
    calls = set()
    for message in messages[start:]:
        if message.get('role') == 'assistant':
            calls.update(call['id'] for call in message.get('tool_calls', ())
                         if call.get('function', {}).get('name') == SAVE)
        elif message.get('role') == 'tool' and message.get('tool_call_id') in calls:
            try:
                payload = json.loads(message.get('content', ''))
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get('ok') is True:
                failed.clear()
                exhausted = False
            elif payload.get('ok') is False:
                failed.add(message['tool_call_id'])
                if len(failed) >= (2 if payload.get('code') == DRAFT_CONFLICT else 3):
                    exhausted = True
            else:
                continue
            cursor = message['tool_call_id']
    if cursor is not None and runtime is not None:
        base[key] = {'input_revision': revision, 'last_id': cursor,
                     'failed': sorted(failed), 'exhausted': exhausted}
    return exhausted


def source_images_from_message(row):
    from services.handlers.chat_context.image_sources import image_sources
    return tuple(SourceImage(name=image['name'], reference=image['reference'])
                 for image in image_sources(row) if image['available'])


def historical_source_images(runtime):
    """Candidates retain provenance; only semantic material selection executes them."""
    if runtime is None or not hasattr(runtime, 'task_execution_state'):
        return ()
    from .direct_loop import content_followup_state
    state = runtime.task_execution_state or content_followup_state(runtime)
    latest = {}
    for artifact in objects(state):
        record = ContentRecord.model_validate_json(artifact.inline_text)
        latest[record.object_key] = record
    images = []
    for record in latest.values():
        for image in record.source_images:
            if image.reference not in [value.reference for value in images]:
                images.append(image)
    return tuple(images)


def current_source_images(request, runtime=None):
    message_id = getattr(request.context_anchor, 'input_message_id', None)
    if not message_id:
        return ()
    row = {'id': message_id, 'role': 'user', 'content': [part.model_dump(mode='json') for part in request.content]}
    images=list(source_images_from_message(row))
    for change in getattr(getattr(runtime,'task_user_changes',None),'items',()):
        if change.delivered and str(change.owner_task_id)==str(request.task_id):
            images.extend(SourceImage(name=attachment.workspace_path.rsplit('/',1)[-1],
                reference=MaterialReference(resource_ref=attachment.resource_ref))
                for attachment in change.attachments if attachment.kind=='image')
    return tuple(images)


def registration_source_images(request, runtime, *, semantic_context=None, document=None):
    # Historic candidates are provenance, not current attachment positions.
    images = list(current_source_images(request, runtime))
    for image in historical_source_images(runtime):
        if image.reference not in [value.reference for value in images]:
            images.append(image)
    # An unfinished prior request may have uploads but no saved document yet.
    # Only add the explicitly selected, server-observed identities; never pick
    # the latest image merely because this turn has no attachment.
    materials = list(semantic_context.materials or ()) if semantic_context is not None else []
    if document is not None:
        materials.extend(material for item in document.items for material in item.materials)
    if materials:
        from .request_resolution import context
        from .image_history import recovered
        snapshot = context(runtime) or {}
        known = [image for row in snapshot.get('requests', ()) for image in row.get('images', ())]
        known += [{'name': image.get('name') or '已生成结果', 'reference': {
            'message_id': image['source_message_id'], 'content_index': image['content_index']}}
            for image in snapshot.get('image_results', ())]
        known += list(recovered(runtime))
        for material in materials:
            if material.reference in [image.reference for image in images]:
                continue
            matched = next((image for image in known
                if MaterialReference.model_validate(image['reference']) == material.reference), None)
            if matched is None:
                raise TaskError('CONTENT_SOURCE_IMAGE_UNAVAILABLE')
            images.append(SourceImage(name=matched.get('name') or '所选参考图', reference=material.reference))
    return tuple(images)


def save(runtime, call, registry, *, has_image_attachments=False, source_images=(), checked_message=None,
         display_gaps=(), author_request=None, allow_implicit_execution_materials=False, confirmation_items=(),
         confirmation_tool=None, request_context=None, waiting_conditions=None, execution_override=None,
         image_plan=False, repair_image_boundary=False, current_images=(), inline_execution=False):
    from services.tools import ToolCall
    from .model_directed import record_calls, call_binding
    from .direct_loop import active_image_methods
    from .methods import REFERENCE_PROMPTS_PROFILE
    value = resolve_updates(SaveContent.model_validate_json(call['arguments']), runtime.task_execution_state)
    if any(update.item.reference_sections is not None for update in value.updates):
        raise TaskError('CONTENT_SECTION_PATCH_REQUIRES_READ')
    if (request_context is None and not getattr(runtime, 'chat_input_facts', None) and '_media_decisions_v1' in getattr(runtime, 'checkpoint_base', {})
            and (image_plan or repair_image_boundary
                 or value.confirmation
                 or waiting_conditions and waiting_conditions.tool)):
        from services.agent.image.ecommerce_planner.workflow import ImageRequestContext
        request_context = ImageRequestContext()
    conditions = value.confirmation or waiting_conditions
    if conditions is not None:
        selected = tuple(range(1, len(value.document.items) + 1)) if conditions.wait_all and value.document else tuple(conditions.wait_for)
        confirmation_items = tuple(sorted(set(confirmation_items) | set(selected)))
        confirmation_tool = conditions.tool if selected else confirmation_tool
    state = runtime.task_execution_state
    base_record = None
    if value.base is not None:
        base_record = _load_record(state, value.base)
        if value.base.sha256 is None:
            value = value.model_copy(update={
                'base': value.base.model_copy(update={'sha256': base_record[0].sha256}),
            })
    arguments = value.model_dump(mode='json')
    if value.delivery_complete:
        arguments.pop('delivery_complete')  # Preserve pre-field call fingerprints.
    if value.show_content is None:
        arguments.pop('show_content')
    if value.message_source is None:
        arguments.pop('message_source')
    else:
        # Preserve fingerprints of completed pre-index calls when new optional fields are absent.
        for key in ('source_image_indices', 'content_index'):
            if arguments['message_source'].get(key) is None:
                arguments['message_source'].pop(key, None)
    if value.new_content is None:
        arguments.pop('new_content')
    if value.confirmation is None:
        arguments.pop('confirmation')
    bound = next((b for b in state.call_bindings if b.call_id == call['id']),None) if state else None
    if bound:
        # Before presence-aware serialization, omitted materials were hashed as [].
        # Only replay the existing call; this never changes its saved artifact.
        legacy_arguments = copy.deepcopy(arguments)
        if value.document is not None:
            for item in legacy_arguments.get('document', {}).get('items', []):
                item.setdefault('materials', [])
        if bound.tool_name != SAVE or bound.arguments_sha256 not in {digest(arguments), digest(legacy_arguments)}:
            raise TaskError('CONTENT_SAVE_CALL_CHANGED')
        artifact = next((a for a in objects(state) if a.source_call_id == call['id']),None)
        if artifact is None: raise TaskError('CONTENT_SAVE_UNCONFIRMED')
        return state, artifact, ContentRecord.model_validate_json(artifact.inline_text).document, value
    if execution_override is not None:
        value = value.model_copy(update={'continue_execution': execution_override,
            **({} if execution_override else {'new_content': None})})
    journal = runtime.checkpoint_base.get('_content_response_v1') or {}
    legacy_prompt_items = (journal.get('version') == 1 and journal.get('phase') == 'proposed'
        and journal.get('projection_source') == 'prompt_items'
        and any(c.get('id') == call['id'] for c in journal.get('calls', ())))
    document = value.document
    from .content_blocks import authoring_format
    staged = any(c.get('id') == call['id'] for c in journal.get('calls', ()))
    text_format = journal.get('text_format') if staged else authoring_format()
    if document is not None and any(item.blocks for item in document.items):
        document = document.model_copy(update={'text_format': text_format})
    if document is not None and (document.shared_blocks or any(item.blocks for item in document.items)):
        if (any(block.id for block in document.shared_blocks)
                or any(item.id or any(block.id for block in item.blocks) for item in document.items)):
            raise TaskError('CONTENT_NEW_ID_HOST_OWNED')
        if not all(item.blocks for item in document.items) or document.display_prefix or any(item.display_prefix for item in document.items):
            raise TaskError('CONTENT_BODY_BLOCKS_CONFLICT')
    # Layout is produced only from the verified author output, never from model notes.
    if document is not None and any(key in document.notes for key in ('_chat_display_layout', '_chat_prompt_items')):
        raise TaskError(INVALID_OBJECT)
    if legacy_prompt_items and document is not None:
        document = document.model_copy(update={'notes': json.dumps({'_chat_prompt_items': True,
            **({'author_notes': document.notes} if document.notes else {})}, ensure_ascii=False)})
    explicit_execution = value.continue_execution and not allow_implicit_execution_materials
    message_proof = None
    if value.message_source is not None:
        if checked_message is None:
            raise TaskError('CONTENT_MESSAGE_SOURCE_UNVERIFIED')
        document, source_images, message_proof = checked_message
        display_gaps = tuple(message_proof.get('display_gaps', ()))
        message_proof = {k: v for k, v in message_proof.items() if k != 'display_gaps'}
    if document is not None and (request_context is not None or source_images and (
            author_request is not None or explicit_execution or value.message_source is not None)):
        from .content_groups import bind_group
        document = bind_group(document, source_images, author_request or '', infer_materials=not explicit_execution,
            semantic_context=request_context, current_images=current_images, image_plan=image_plan)
    if image_plan and document is not None and value.base is None and value.message_source is None:
        from .material_binding import check_authoring
        if (any(block.purpose is None for block in document.shared_blocks)
                or any(not any(block.purpose == 'input' for block in item.blocks)
                    or any(block.purpose is None for block in item.blocks) for item in document.items)):
            raise TaskError('CONTENT_IMAGE_PROMPT_BOUNDARY_REQUIRED')
        for item in document.items:
            check_authoring(item, source_images, request_context, requires_choice=bool(current_images))
    if (not image_plan and value.message_source is None and document is not None
            and value.continue_execution and has_image_attachments and any(not item.materials for item in document.items)):
        raise TaskError(ATTACHMENT_USAGE_REQUIRED)
    proposal = runtime.checkpoint_base.get('_content_response_v1') or {}
    proposal_id = (proposal.get('proposal_id') if any(c.get('id') == call['id'] for c in proposal.get('calls', ())) else None)
    save_seed = proposal_id or call['id']
    identity = message_identity(message_proof) if message_proof is not None else [str(runtime.task_id), save_seed]
    object_key = 'object-'+digest(identity)[:32]
    revision = 1
    # Importing a completed message supplies an execution source without
    # claiming to have run any currently active authoring method.
    methods = active_image_methods(runtime) if value.document is not None and not inline_execution else {}
    method_key = value.method_skill_id
    if method_key is not None and method_key not in methods:
        raise TaskError('CONTENT_METHOD_NOT_ACTIVE')
    if method_key is None and methods:
        if len(methods) > 1:
            raise TaskError('CONTENT_METHOD_SELECTION_REQUIRED')
        method_key, = methods
    presentation_profile = REFERENCE_PROMPTS_PROFILE if method_key and methods[method_key][0] == REFERENCE_PROMPTS_PROFILE else None
    if legacy_prompt_items:
        presentation_profile = None
    if base_record is not None:
        prior_artifact, prior_record, _ = base_record
        previous = prior_record.document
        confirmation_items = tuple(sorted(set(confirmation_items) | set(prior_record.confirmation_items)))
        confirmation_tool = prior_record.confirmation_tool or confirmation_tool
        source_images = prior_record.source_images
        presentation_profile = prior_record.presentation_profile
        if not is_current(state, prior_artifact.id):
            raise TaskError('CONTENT_BASE_VERSION_CHANGED')
        object_key, revision = prior_record.object_key, prior_record.revision+1
        items = list(previous.items); indices = set()
        for update in value.updates:
            if update.item_index in indices or update.item_index > len(items): raise TaskError('CONTENT_UPDATE_INVALID')
            old = items[update.item_index - 1]
            patch = update.item.model_dump(mode='json', exclude_unset=True)
            if patch.pop('clear_title', False):
                patch['title'] = None
            if update.item.block_ops:
                from .content_blocks import apply_operations, identity
                blocks = old.blocks or (ContentBlock(id=identity(object_key, 'legacy', update.item_index),
                    title='原始完整内容', text='\n\n'.join(v for v in (old.display_prefix, old.body) if v)),)
                patch.pop('block_ops', None)
                if 'body' in patch or 'display_prefix' in patch:
                    raise TaskError('CONTENT_BODY_BLOCKS_CONFLICT')
                patch.update(blocks=apply_operations(blocks, update.item.block_ops,
                    f'{runtime.task_id}:{save_seed}:{update.item_index}'), body='', display_prefix=None)
            elif old.blocks and 'body' in patch:
                raise TaskError('CONTENT_BODY_BLOCKS_CONFLICT')
            revised = ContentItem.model_validate({**old.model_dump(mode='json'), **patch})
            if repair_image_boundary and request_context is not None:
                from .content_blocks import check_image_boundary_repair
                check_image_boundary_repair(previous, old, revised, preserve_text=request_context.content_change != 'body')
            items[update.item_index - 1] = revised
            indices.add(update.item_index)
        document = previous.model_copy(update={'items':tuple(items)})
        if value.shared_block_ops:
            from .content_blocks import apply_operations, identity
            # Shared changes deliberately affect every scheme, including legacy
            # items; expose one lossless block rather than guessing old headings.
            document = document.model_copy(update={'items': tuple(item if item.blocks else item.model_copy(update={
                'blocks': (ContentBlock(id=identity(object_key, 'legacy', index), title='原始完整内容',
                    text='\n\n'.join(v for v in (item.display_prefix, item.body) if v)),),
                'body': '', 'display_prefix': None}) for index, item in enumerate(document.items, 1))})
            document = document.model_copy(update={'shared_blocks': apply_operations(
                document.shared_blocks, value.shared_block_ops, f'{runtime.task_id}:{save_seed}:shared', allow_empty=True)})
    if document.shared_blocks or any(item.blocks for item in document.items):
        from .content_blocks import assign_document
        document = assign_document(document, object_key)
        presentation_profile = None
    if conditions is not None and conditions.wait_all:
        confirmation_items = tuple(range(1,len(document.items)+1))
        confirmation_tool = conditions.tool
    from .methods import presentation_issues, ContentPresentationError
    issues = presentation_issues(document, presentation_profile)
    if issues:
        if value.base is not None:
            for issue in issues:
                for position, update in enumerate(value.updates):
                    issue['path'] = issue['path'].replace(
                        f'$.document.items[{update.item_index - 1}].', f'$.updates[{position}].item.')
        raise ContentPresentationError(issues, presentation_profile)
    if (presentation_profile == REFERENCE_PROMPTS_PROFILE or document.version == 2 and has_complete_prompt_bodies(document)
            or document.version == 3 and request_context is not None and request_context.media.tool != 'generate_video'
                and 'video' not in request_context.deliveries and (request_context.media.tool == 'generate_image'
                or request_context.reference_usage is not None
                or bool(request_context.size.model_dump(exclude_none=True)) or request_context.size_rules)) and value.message_source is None:
        from services.handlers.image_size_requirements import image_draft_options_schema
        from services.tools.argument_validation import _issues

        changed_options = ([update.item.options for update in value.updates if 'options' in update.item.model_fields_set]
                           if base_record is not None else [item.options for item in document.items])
        options_schema = image_draft_options_schema()
        if any(_issues(options, options_schema) for options in changed_options):
            raise TaskError('CONTENT_IMAGE_OPTIONS_INVALID')
    if display_gaps:
        # Store separators around existing display prefixes in the v2 notes slot.
        # Earlier readers can still validate and execute these same item bodies.
        layout = []
        for gap, item in zip(display_gaps[:-1], document.items, strict=True):
            before, prefix, after = gap.rpartition(item.display_prefix or '')
            if not prefix:
                raise TaskError(INVALID_OBJECT)
            layout.append([before, after])
        notes = json.loads(document.notes) if document.notes else {}
        notes['_chat_display_layout'] = [*layout, display_gaps[-1]]
        document = ContentDocument.model_validate({**document.model_dump(),
            'notes': json.dumps(notes, ensure_ascii=False, separators=(',', ':'))})
    if any(not 1 <= index <= len(document.items) for index in confirmation_items):
        raise TaskError('CONTENT_CONFIRMATION_ITEMS_REQUIRED')
    body = ContentRecord(version=document.version,object_key=object_key,revision=revision,document=document,source_images=source_images,
                         base_artifact_id=value.base.artifact_id if value.base else None,
                         presentation_profile=presentation_profile, confirmation_items=confirmation_items,
                         confirmation_tool=confirmation_tool).model_dump_json(exclude={
                             name for name, present in (
                                 ('source_images', source_images), ('presentation_profile',presentation_profile),
                                 ('confirmation_items', confirmation_items), ('confirmation_tool', confirmation_tool))
                             if not present})
    # Content records share the Artifact character cap and the existing task
    # byte budget. A separate 50KB cap rejected otherwise valid Chinese drafts.
    if len(body) > MAX_INLINE_TEXT_CHARS:
        raise TaskError('CONTENT_OBJECT_TOO_LARGE')
    checksum = hashlib.sha256(body.encode()).hexdigest()
    if message_proof is not None and (existing := message_artifact(state, message_proof)) is not None:
        if existing.sha256 != checksum:
            raise TaskError('CONTENT_MESSAGE_SOURCE_ALREADY_REGISTERED')
        return state, existing, document, value
    for artifact in objects(state):
        if artifact.sha256 == checksum: return state, artifact, document, value
    parsed = ToolCall(call['id'], SAVE, arguments)
    from .reducer import digest as input_digest
    state = record_calls(runtime.task_execution_state, runtime.task_bootstrap, [parsed], registry,
                         input_sha256=input_digest(sorted(getattr(runtime, 'task_direct_seen', ()))))
    step, requirement = call_binding(state, parsed)
    from .contracts import MethodBinding
    method=None
    if method_key is not None:
        profile, retire, source = methods[method_key]
        selected = runtime.skill_runtime.directory[method_key]
        active = runtime.skill_runtime.active[method_key]
        method=MethodBinding(package_id=selected.package_id,skill_key=method_key,revision=active.revision,
            body_sha256=active.body_sha256,profile_id=profile,contract_source=source,
            requirement_ids=(requirement.id,),image_count=len(document.items),retire_on_complete=retire)
    elif base_record and base_record[0].image_method is not None:
        method = base_record[0].image_method.model_copy(update={'requirement_ids': (requirement.id,)})
    # Providers may reuse a call ID in a different task in the same conversation.
    artifact_id = 'content-' + digest([str(state.root_task_id), step.id])[:32]
    artifact = Artifact(id=artifact_id, kind='text', reference=f'task-text:{state.root_task_id}:{artifact_id}',
        sha256=checksum, inline_text=body, source_task_id=UUID(str(runtime.task_id)), delivery_task_id=UUID(str(runtime.task_id)),
        source_call_id=call['id'], step_id=step.id, validations=('artifact.exists', BLOCK_TAG if document.version == 3 else TAG),image_method=method)
    state = register_artifacts(state,[artifact])
    return complete_step(state,step.id,[artifact.id],owner_task_id=runtime.task_id), artifact, document, value


def message_identity(proof):
    return [proof[key] for key in ('message_id', 'content_index', 'sha256', 'context_revision')]


def message_artifact(state, proof):
    identity = message_identity(proof)
    for artifact in reversed(objects(state)):
        record = ContentRecord.model_validate_json(artifact.inline_text)
        try:
            source = json.loads(record.document.notes or '{}').get('message_source')
            if source and message_identity(source) == identity:
                return artifact
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
    return None


def image_materials(images, indices):
    if len(set(indices)) != len(indices) or any(index < 1 or index > len(images) for index in indices):
        raise TaskError('CONTENT_SOURCE_IMAGE_UNAVAILABLE')
    return [Material(reference=images[index - 1].reference, role='原图参考', usage='input') for index in indices]


def _selected_image_inputs(record, indices, inputs):
    if not record.source_images:
        # A single registered execution image already answers the only possible
        # selection. Indices cannot select a subset of multiple bound images.
        if indices == (1,) and len(inputs) == 1:
            return inputs
        raise TaskError('CONTENT_SOURCE_IMAGE_UNAVAILABLE')
    materials = image_materials(record.source_images, indices)
    selected = [material.reference.model_dump(mode='json', exclude_none=True) for material in materials]
    if inputs:
        registered = [{key: value for key, value in image.items() if key != 'role'} for image in inputs]
        if selected != registered:
            raise TaskError('CONTENT_ARGUMENT_CONFLICT')
        return inputs
    return [{**reference, 'role': '原图参考'} for reference in selected]


def is_regeneration_variant(value):
    return isinstance(value, str) and re.fullmatch(
        r'regenerate:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value
    ) is not None


def _legacy_image_options(options, original_goal, has_reference):
    """Translate old image-only fields at execution, preserving archive identity."""
    if not {'width', 'height'}.intersection(options):
        return options

    result = dict(options)
    pixels = {key: result.pop(key) for key in ('width', 'height') if key in result}
    requirement = result.get('size_requirement')
    if requirement is not None:
        raise TaskError('CONTENT_ARGUMENTS_INVALID')
    if (len(pixels) != 2 or any(type(value) is not int or value < 1 for value in pixels.values())):
        raise TaskError('CONTENT_ARGUMENTS_INVALID')
    # Legacy exact pixel metadata already specifies its ratio. Do not emit a
    # second retired aspect hint which can conflict with a current typed canvas.
    result.pop('aspect_ratio', None)
    result['size_requirement'] = {'mode': 'explicit', **pixels}
    return result


def compile_input(state, name, arguments, reference, *, allow_old=False, request_context=None):
    """Copy the one saved execution text; adapters only translate parameter names."""
    from services.tools.catalog import build_tool_catalog
    from services.tools.argument_validation import _issues
    selection_type = ImageContentReference if name == 'generate_image' else ContentReference
    selection = selection_type.model_validate(reference)
    if isinstance(selection, ImageContentReference) and selection.regenerate is not None:
        # User evidence is used at the chat boundary and never becomes part of a native proof.
        selection = selection.model_copy(update={'regenerate': None})
    artifact, record, item = _load_record(state, selection)
    if selection.plan_id:
        selection = selection.model_copy(update={'item_index': plan_index(record.document, selection.plan_id, record.object_key)})
        reference = {**reference, 'item_index': selection.item_index}
    if not allow_old and not is_current(state, artifact.id):
        raise TaskError('CONTENT_BASE_VERSION_CHANGED')
    block_ids = selection.block_ids if isinstance(selection, ImageContentReference) else None
    from .content_blocks import MARKDOWN_FORMAT, selected_blocks
    if name == 'generate_image':
        execution_ids = (tuple(block.id for block in selected_blocks(record.document, item) if block.purpose == 'input')
                         if has_image_input(item.blocks) else ())
        if block_ids is None and execution_ids and not allow_old:
            block_ids = execution_ids
        if block_ids is None and record.document.text_format == MARKDOWN_FORMAT:
            raise TaskError('CONTENT_BLOCK_SELECTION_REQUIRED')
        if block_ids is not None:
            if any(block.purpose == 'display' for block in selected_blocks(record.document, item, block_ids)):
                raise TaskError('CONTENT_BLOCK_DISPLAY_ONLY')
            if execution_ids and not allow_old and set(block_ids) != set(execution_ids):
                raise TaskError('CONTENT_IMAGE_PROMPT_SELECTION_INCOMPLETE')
    text = render_plan(record.document, item, block_ids)
    if block_ids is not None:
        block_ids = tuple(b.id for b in selected_blocks(record.document, item, block_ids))
        selection = selection.model_copy(update={'block_ids': block_ids})
    from .material_binding import execution_inputs
    inputs = execution_inputs(item.materials)
    result = dict(item.options)
    if name == 'generate_image':
        if (execution_ids and not allow_old and request_context is not None
                and (selection.image_override or selection.source_image_indices)):
            from .material_binding import identity
            if selection.image_override:
                selected_images = selection.image_override
            else:
                selected_images = _selected_image_inputs(record, selection.source_image_indices, inputs)
            expected = execution_inputs(request_context.materials or ()) or inputs
            if [identity(image) for image in selected_images] != [identity(image) for image in expected]:
                raise TaskError('CONTENT_IMAGE_MATERIAL_SELECTION_CHANGED')
        if selection.image_override:
            inputs = execution_inputs(tuple(Material(reference=image, role='原图参考', usage='input')
                                            for image in selection.image_override))
            if result.get('size_requirement', {}).get('mode') == 'inherit_reference':
                # The old index belongs to the original material array. A new
                # image selection keeps its own canvas/receipt authoritative.
                result.pop('size_requirement')
            if result.get('aspect_ratio') == 'auto':
                result.pop('aspect_ratio')
            receipts = content_image_receipts(state)
            previous = receipts.get((artifact.id, selection.item_index))
            if previous:
                result = {**previous['specs'], **result}
            result.pop('mode', None)
        elif selection.without_reference:
            if request_context is not None and request_context.reference_usage == 'input':
                raise TaskError('CONTENT_IMAGE_INPUT_REQUIRED')
            if inputs and not (allow_old or request_context is not None
                    and request_context.reference_usage == 'analysis'):
                raise TaskError('CONTENT_ARGUMENT_CONFLICT')
            inputs = []
        elif indices := selection.source_image_indices:
            selected = _selected_image_inputs(record, indices, inputs)
            if inputs:
                selection = selection.model_copy(update={'source_image_indices': None})
            inputs = selected
        elif record.source_images and not inputs and not allow_old:
            confirmed_choice = bool(execution_ids) and 'materials' in item.model_fields_set
            analysis = [material.reference for material in item.materials if material.usage == 'analysis']
            if not confirmed_choice and not all(image.reference in analysis for image in record.source_images):
                raise TaskError('CONTENT_SOURCE_IMAGE_SELECTION_REQUIRED')
        if {'width', 'height'}.intersection(item.options):
            result = _legacy_image_options(result, state.original_goal, bool(inputs))
        if not inputs and request_context is not None and request_context.reference_usage == 'input':
            raise TaskError('CONTENT_IMAGE_INPUT_REQUIRED')
        mode='image_to_image' if inputs else 'text_to_image'
        if result.get('mode',mode)!=mode: raise TaskError('CONTENT_ARGUMENT_CONFLICT')
        if item.blocks:
            from .content_blocks import image_prompt_budget
            if not image_prompt_budget(record.document, item, mode=mode, block_ids=block_ids)['fits']:
                raise TaskError('CONTENT_IMAGE_PROMPT_TOO_LONG')
        result.update(prompt=text,references=inputs,mode=mode)
        result.setdefault('plan_item_id',reference['artifact_id']+':'+str(reference['item_index']))
        variant = arguments.get('variant_id')
        if is_regeneration_variant(variant):
            result['variant_id'] = variant
        else:
            result.setdefault('variant_id', result['plan_item_id']+'/1')
    elif name == 'generate_video':
        if inputs: raise TaskError('CONTENT_MATERIAL_NOT_SUPPORTED_BY_TOOL')
        from services.task_execution.video_operations import VIDEO_ASPECT_RATIO

        # The registered draft may repeat the native output ratio as an option.
        # Its selector is model-facing, while the native tool accepts only prompt.
        if result.get('aspect_ratio') in ('16:9', VIDEO_ASPECT_RATIO):
            result.pop('aspect_ratio')
        if result:
            raise TaskError('CONTENT_VIDEO_OPTIONS_UNSUPPORTED')
        result['prompt'] = text
    elif name == 'code_execute':
        if inputs: raise TaskError('CONTENT_MATERIAL_NOT_SUPPORTED_BY_TOOL')
        from services.handlers.chat.content_tools import inject_source_code
        if not isinstance(arguments.get('code'),str): raise TaskError('CONTENT_FILE_CODE_REQUIRED')
        result['code'] = inject_source_code(arguments['code'],text)
    else:
        raise TaskError('CONTENT_TOOL_ADAPTER_UNAVAILABLE')
    for key,value in arguments.items():
        if key=='code' and name=='code_execute': continue
        if key in {'prompt','references','source_prompt','chat_input','chat_text_source','plan_source','content_source'}:
            raise TaskError('CONTENT_ARGUMENT_CONFLICT')
        if key in result and digest(result[key])!=digest(value): raise TaskError('CONTENT_ARGUMENT_CONFLICT')
        result[key] = value
    parameters = build_tool_catalog().require(name).to_schema()['function']['parameters']
    if _issues(result,parameters): raise TaskError('CONTENT_ARGUMENTS_INVALID')
    proof = {'version':1,'source':{**selection.model_dump(mode='json', exclude_none=True), 'sha256': artifact.sha256},
             'tool':name,'arguments':arguments,'arguments_sha256':digest(result)}
    if name=='generate_image': result['source_prompt']={'content_object':proof}
    binding = {'kind':'content_object','reference':proof['source'],'input_arguments':arguments,'allow_old':allow_old,
               'text':text,'mode':'exact','proof':proof}
    if item.blocks:
        from .content_blocks import selected_blocks
        binding['assembly'] = {'version': 2 if record.document.text_format == MARKDOWN_FORMAT or block_ids is not None else 1,
            'plan_id': item.id, 'body_sha256': block_hash(record.document, item, block_ids),
            'block_ids': [b.id for b in selected_blocks(record.document, item, block_ids)]}
    return result,binding
