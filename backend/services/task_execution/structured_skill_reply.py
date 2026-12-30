"""Strict provider output for first-time structured drafts and its append-only Markdown projection."""
from dataclasses import dataclass
import io
import json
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
    '实际限制也标为 input。根据内容判断用途，不要求固定标题。'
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
                     'description': '本轮具体、完整的可见内容，补全示例模板中的空白和占位语。'},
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


@dataclass(frozen=True)
class StrictOutcome:
    document: dict | None = None
    clarification: str | None = None
    failure: dict | None = None
    notice: str = ''


def _declared_path(schema, location):
    """Return the nearest declared container for unknown keys. Positions are one-based."""
    path = '$'
    for part in location:
        if type(part) is int and 'items' in schema:
            path += f'[{part + 1}]'
            schema = schema['items']
        elif part in schema.get('properties', {}):
            path += '.' + part
            schema = schema['properties'][part]
        else:
            break
    return path


def _failure(stage, code, reason, *, invalid=(), missing=(), fields=(), **counts):
    # Only host constants, counts and one-based structural positions are public.
    failure = dict(stage=stage, code=code, **counts)
    for key, positions, label in (('missing_items', missing, '缺少'), ('invalid_items', invalid, '需修正')):
        if positions:
            failure[key] = sorted(positions)
            reason += '，' + label + '、'.join(f'第{i}项' for i in failure[key])
    if fields:
        failure['fields'] = list(fields)
        reason += '，请核对' + '、'.join(failure['fields'])
    return StrictOutcome(failure=failure, notice=f'{reason}，尚未保存。')


class SkillDraft:
    def __init__(self, format, instructions, *, image_count=None):
        self.schema = format['json_schema']['schema']
        self.image_plan = format['json_schema']['name'] == 'image_plan'
        self.image_count = image_count
        self.instructions = instructions
        self.source = io.StringIO()
        self.size = 0
        self.visible = ''
        self.clarification = None
        self.invalid = False
        self._outcome = None

    def feed(self, chunk):
        if self.invalid or self._outcome is not None:
            return ''
        try:
            self.size += len(chunk.encode('utf-8'))
        except UnicodeError:
            self.invalid = True
            return ''
        try:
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
        return self.finalize('stop').document

    def finalize(self, finish_reason, *, has_calls=False):
        """Seal one provider response. Repeated reads never reinterpret a partial stream."""
        if self._outcome is None:
            self._outcome = self._evaluate(finish_reason, has_calls)
            self.clarification = self._outcome.clarification
        return self._outcome

    def _evaluate(self, finish_reason, has_calls):
        if has_calls:
            return _failure('response', 'unexpected_calls', '正文响应夹带工具调用')
        if finish_reason != 'stop':
            if finish_reason == 'length':
                return _failure('response', 'length', '正文输出达到长度限制')
            return _failure('response', 'interrupted', '正文响应未正常结束')
        if self.size > MAX_BYTES:
            return _failure('bytes', 'too_large', '正文超过字节上限')
        if self.invalid:
            return _failure('bytes', 'invalid_encoding', '正文编码无效')
        raw = self.source.getvalue()
        if not raw.strip():
            return _failure('json', 'empty', '未收到正文')
        try:
            if not raw.lstrip().startswith('{'):
                # The strict decoder only accepts objects. A complete scalar or
                # array is a shape failure, not a reason to infer missing items.
                json.loads(raw)
                return _failure('protocol', 'invalid_schema', '正文根节点必须是对象', fields=['$'])
            value = decode_tool_arguments(raw)
            # Escaped lone surrogates can also occur outside visible Markdown.
            json.dumps(value, ensure_ascii=False).encode('utf-8')
        except (ValueError, RecursionError):
            return _failure('json', 'invalid_json', '正文 JSON 不完整或无效')

        bounds = self.schema['properties']['items']
        invalid, fields = set(), {}

        def locate(path):
            # Validation scans all received items, including excess attempts.
            # Keep diagnostics bounded by the contract, not the payload size.
            if (len(path) >= 2 and path[0] == 'items' and type(path[1]) is int
                    and path[1] < bounds['maxItems']):
                invalid.add(path[1] + 1)
            if len(fields) < 4:
                fields[_declared_path(self.schema, path)] = None

        issues = _issues(value, self.schema, image_hints=False, on_issue=locate)
        items = value.get('items')
        if 'clarification' in value:
            if issues or items or value.get('shared_blocks') or self.visible:
                locate(('clarification',))
                return _failure('protocol', 'invalid_clarification', '澄清格式无效或与正文混用', invalid=invalid, fields=fields)
            return StrictOutcome(clarification=value['clarification'].strip())

        expected = self.image_count
        if expected is None and bounds['minItems'] == bounds['maxItems']:
            expected = bounds['minItems']
        if isinstance(items, list) and expected is not None and len(items) != expected:
            locate(('items',))
            return _failure('items', 'count_mismatch', f'正文约定{expected}项，收到{len(items)}项',
                            expected_count=expected, actual_count=len(items),
                            missing=range(len(items) + 1, expected + 1), invalid=invalid, fields=fields)
        if issues:
            return _failure('protocol', 'invalid_schema', '正文结构不符合约定', invalid=invalid, fields=fields)
        if not items:
            return _failure('items', 'empty_items', '正文没有交付项', fields=['$.items'])

        shared = value['shared_blocks']
        shared_input = not self.image_plan and any(block['purpose'] == 'input' for block in shared)
        for index, blocks in enumerate([shared, *(item['blocks'] for item in items)]):
            if index and not shared_input and not any(block['purpose'] == 'input' for block in blocks):
                locate(('items', index - 1, 'blocks'))
            for position, block in enumerate(blocks):
                body = block['markdown'].strip()
                if not body or (block['purpose'] == 'input' and any(
                        _PLACEHOLDER.fullmatch(line.strip()) and line.strip() in self.instructions
                        for line in body.splitlines())):
                    if not index:
                        locate(('shared_blocks', position, 'markdown'))
                        return _failure('content', 'invalid_shared', '共享正文为空或含未替换的模板占位语', fields=fields)
                    locate(('items', index - 1, 'blocks', position, 'markdown'))
        if invalid:
            return _failure('content', 'invalid_content', '正文缺少有效内容或含模板占位语', invalid=invalid, fields=fields)
        if markdown(value) != self.visible:
            return _failure('projection', 'visible_mismatch', '正文与已显示的预览不一致')
        for block in ordered_blocks(value):
            block['text'] = block.pop('markdown')
        return StrictOutcome(document=value)
