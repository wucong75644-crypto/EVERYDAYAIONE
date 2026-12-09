"""Strict provider output for first-time structured drafts and its append-only Markdown projection."""
import io
import os
import re

from pydantic_core import from_json

from services.adapters.dashscope.chat_adapter import STRICT_JSON_MODELS
from services.tools.argument_validation import _issues, decode_tool_arguments

from .content_blocks import BODY_LIMIT
from .content_delivery import MAX_BYTES

GUIDANCE = (
    '这是 Skill 新稿。遵循 Skill 和用户的内容、语言及排版要求，在指定 JSON 中创作一次完整正文。'
    '每个方案是一项；没有章节的一段提示词就是一个板块。'
    'markdown 直接写实际要展示的完整 Markdown（含本来需要的主标题和副标题），按原展示顺序给出。'
    '方案和板块可选的 title 只用于搜索，且只填原文确实有的标题；没有标题就省略。'
    '开头、方案标题、参考分析等只供阅读的独立板块填 purpose=display；'
    '实际交给下游工具的完整提示、负面要求或其他执行正文填 purpose=input。'
    '没有独立标题的一段完整提示词直接填 input；不要为配合字段新增章节。'
    '仅各方案共同内容放在 shared_blocks，先输出该数组，无共同内容填 []，再输出 items。'
    '每个板块先写 markdown，让正文可以边写边显示。'
    '示例里的空白标签、括号说明与模板占位语必须用本次实际创作的内容替换。完整生图提示词若是交付的一部分，写出可直接给图像模型的具体主体、保留要求、场景、材质和构图；负面限制若是交付的一部分，写出本方案的具体限制。'
    '默认继承本轮已经确认的材料和规格；方案需要单独选择时，按当前目录填写 materials，'
    '只供分析用 analysis、确实传给生图用 input。'
    '输出比例、分辨率等执行参数由平台从本轮已确认的规格设置；Markdown 保留必要的商品尺寸与视觉构图。'
    '本轮只返回 JSON 成果正文和素材选择，登记由平台完成。'
)
IMAGE_PLAN_GUIDANCE = (
    '这是图片方案新稿，沿用上面的正文格式并遵循用户要求及适用的 Skill。'
    '提示词拆解、替换建议和使用说明标为 display。每个方案必须有自己的完整生图提示词，'
    '实际限制也标为 input。根据内容判断用途；标题和章节遵循当前Skill与用户要求，不自行取消，也不为JSON字段额外添加。'
    '明确的比例、分辨率和格式填对应 options。确实缺少资料或多个候选无法唯一确定时，'
    '填 clarification 为一条具体问题，shared_blocks 和 items 都填 []。'
)
_PLACEHOLDER = re.compile(r'【[^【】\r\n]+】')


def object_schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def supported(gateway):
    return (os.getenv('CHAT_SKILL_STRICT_REPLY_ENABLED', 'true').lower() in {'true', '1', 'yes'}
            and getattr(gateway, 'provider', None) == 'dashscope' and getattr(gateway, 'model_id', None) in STRICT_JSON_MODELS)


def requires_skill_tools(skills):
    if skills is None:
        return False
    for active in (*skills.active.values(), *skills.resident.values()):
        metadata = skills.directory[active.skill_key].catalog_metadata
        if active.deferred_asset_ids or metadata.required_capabilities:
            return True
    return False


def inherit_material_selection(context, images, *, image_plan=False):
    if context is None:
        return False
    if context.reference_usage == 'analysis':
        return True
    if context.materials is not None:
        return not image_plan or any(material.usage == 'input' for material in context.materials)
    return context.reference_usage == 'input' and len(images) == 1


def response_format(count, *, inherit_materials=False, require_materials=False, image_plan=False):
    title = {'type': 'string', 'minLength': 1, 'maxLength': 300}
    block = object_schema({
        'markdown': {'type': 'string', 'minLength': 1, 'maxLength': BODY_LIMIT,
                     'description': '本轮具体、完整的可见Markdown；保留Skill及用户要求的全部标题、章节和正文，title索引可选不代表可见标题可省略。'},
        'purpose': {'type': 'string', 'enum': ['display', 'input']},
        'title': title,
    }, ('markdown', 'purpose'))
    material = object_schema({
        'reference': object_schema({
            'image_ref': {'type': 'string'}, 'resource_ref': {'type': 'string'},
            'file_id': {'type': 'string'}, 'asset_id': {'type': 'string'},
        }),
        'role': {'type': 'string', 'minLength': 1, 'maxLength': 200},
        'usage': {'type': 'string', 'enum': ['input', 'analysis']},
    }, ('reference', 'role', 'usage'))
    properties = {
        'blocks': {'type': 'array', 'items': block, 'minItems': 1, 'maxItems': 100},
        'title': title,
        'materials': {'type': 'array', 'items': material, 'maxItems': 16},
    }
    if image_plan:
        from services.handlers.image_size_requirements import image_draft_options_schema
        native_options = image_draft_options_schema()['properties']
        properties['options'] = object_schema({
            field: native_options[field] for field in ('aspect_ratio', 'resolution', 'output_format')})
    if inherit_materials:
        properties.pop('materials')
    item = object_schema(properties, ('blocks', 'materials') if require_materials else ('blocks',))
    schema = object_schema({
        'shared_blocks': {'type': 'array', 'items': block, 'maxItems': 100},
        'items': {'type': 'array', 'items': item, 'minItems': 0 if image_plan else count or 1,
                  'maxItems': count or 100},
    }, ('shared_blocks', 'items'))
    if image_plan:
        schema['properties']['clarification'] = {'type': 'string', 'minLength': 1, 'maxLength': 1000, 'pattern': r'\S'}
    return {'type': 'json_schema', 'json_schema': {'name': 'image_plan' if image_plan else 'skill_draft',
                                                   'strict': True, 'schema': schema}}


def ordered_blocks(value):
    shared = value.get('shared_blocks')
    if not isinstance(shared, list):
        return
    yield from shared
    items = value.get('items')
    if isinstance(items, list):
        for item in items:
            blocks = item.get('blocks') if isinstance(item, dict) else None
            if not isinstance(blocks, list):
                return
            yield from blocks


def markdown(value):
    parts = []
    for block in ordered_blocks(value):
        text = block.get('markdown') if isinstance(block, dict) else None
        if not isinstance(text, str) or not text:
            break
        parts.append(text)
    return '\n\n'.join(parts)


class SkillDraft:
    def __init__(self, format, instructions, *, image_count=None, output_bindings=()):
        self.schema = format['json_schema']['schema']
        self.image_plan = format['json_schema']['name'] == 'image_plan'
        self.image_count = image_count
        self.instructions = instructions
        self.source = io.StringIO()
        self.size = 0
        self.visible = ''
        self.clarification = None
        self.invalid = False
        self.output_bindings = output_bindings
        self.output_issues = []
        self.repairable = True
        self.format = format

    def feed(self, chunk):
        if self.invalid:
            return ''
        try:
            self.size += len(chunk.encode('utf-8'))
            if self.size > MAX_BYTES:
                self.invalid = True
                return ''
            self.source.write(chunk)
            value = from_json(self.source.getvalue(), allow_partial='trailing-strings')
            text = markdown(value) if isinstance(value, dict) else ''
            text.encode('utf-8')
        except (UnicodeError, ValueError):
            # A JSON escape or string can span provider chunks.
            return ''
        if not text.startswith(self.visible):
            return ''
        delta = text[len(self.visible):]
        self.visible = text
        return delta

    def completed(self):
        if self.invalid:
            self.repairable = False
            self.output_issues = [{'path': '$', 'reason': '输出超过允许容量，不能自动重试'}]
            return None
        try:
            value = decode_tool_arguments(self.source.getvalue())
            text = markdown(value)
            self.output_issues = _issues(value, self.schema, image_hints=False)
            if self.output_issues:
                return None
            if text != self.visible:
                self.output_issues = [{'path': '$', 'reason': '完整正文与已显示草稿不一致'}]
                return None
            text.encode('utf-8')
        except (ValueError, RecursionError):
            self.output_issues = [{'path': '$', 'reason': '输出不是完整、有效的JSON，请保留原稿内容并修正JSON结构'}]
            return None
        if self.image_plan:
            if 'clarification' in value:
                if not value['items'] and not value['shared_blocks']:
                    self.clarification = value['clarification'].strip()
                else:
                    self.output_issues = [{'path': '$.clarification', 'reason': 'clarification仅用于无法写稿时提出具体问题，不能与方案正文同时提交；已有完整方案时删除clarification字段'}]
                return None
            if not value['items'] or self.image_count is not None and len(value['items']) != self.image_count:
                self.output_issues = [{'path': '$.items', 'reason': f'条目数量错误：要求{self.image_count or 1}项，实际{len(value["items"])}项'}]
                return None
        for block in ordered_blocks(value):
            body = block['markdown'].strip()
            if not body or (block['purpose'] == 'input' and any(
                    _PLACEHOLDER.fullmatch(line.strip()) and line.strip() in self.instructions
                    for line in body.splitlines())):
                self.output_issues = [{'path': '$.items[].blocks[].markdown', 'reason': '正文为空或仍包含Skill模板占位语，须填写实际内容'}]
                return None
        # A readable memo/translation is a valid Skill result without executable
        # input. Only image-plan authoring requires an input body per plan.
        if self.image_plan and any(not any(block['purpose'] == 'input' for block in item['blocks'])
                                   for item in value['items']):
            self.output_issues = [{'path': f'$.items[{i}].blocks', 'reason': '图片方案缺少purpose=input的完整执行正文，阅读说明不能代替执行正文'}
                                  for i, item in enumerate(value['items']) if not any(b['purpose'] == 'input' for b in item['blocks'])]
            return None
        for block in ordered_blocks(value):
            block['text'] = block.pop('markdown')
        if self.output_bindings:
            from .content_objects import ContentDocument
            from .skill_output_contract import validate, SkillOutputError
            # Public material selectors/options are normalized later by their
            # own boundary. Content validation must not reinterpret those fields.
            document = ContentDocument.model_validate({'version': 3, 'text_format': 'markdown_complete_v1',
                'shared_blocks': value['shared_blocks'],
                'items': [{'blocks': item['blocks']} for item in value['items']]})
            try:
                validate(document, self.output_bindings)
            except SkillOutputError as error:
                self.output_issues = error.issues
                return None
        return value
