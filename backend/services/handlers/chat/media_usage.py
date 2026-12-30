"""Check media examples against the exact current workflow projection and input parser."""
import re

from pydantic import ValidationError

from services.task_execution.content_objects import ContentReference, ImageContentReference, image_call_guidance
from services.task_execution.image_reference_catalog import ImageReferences
from services.task_execution.inline_image_action import InlineRequest, SingleImageEdit
from services.task_execution.methods import PlanSource
from services.tools.definitions.usage import Example, _checked_sample
from services.tools.model_contracts import offered_argument_error

from .content_tools import model_tools


_ID = '11111111-1111-4111-8111-111111111111'


def _public_projection(tools, fields):
    # Only the already advertised handles are used. No request, artifact or file lookup.
    source = fields.get('content_source', {}).get('properties', {})
    if 'content_ref' not in source and 'image_ref' not in fields:
        return tools, None
    refs = ImageReferences({'input_message_id': _ID})
    override = source.get('image_override', {}).get('anyOf', ())
    images = next((branch['items']['properties']['image_ref'] for branch in override
                   if 'image_ref' in branch.get('items', {}).get('properties', {})), {})
    handles = fields.get('image_ref', images).get('enum', ())
    documents = source.get('content_ref', {}).get('enum', ())
    for index, handle in enumerate(handles):
        if not isinstance(handle, str) or not re.fullmatch(r'img_[0-9a-f]{10}_[1-9][0-9]*', handle):
            return [], None
        refs.references[handle] = {'message_id': _ID, 'content_index': index}
    for index, handle in enumerate(documents):
        if not isinstance(handle, str) or not re.fullmatch(r'doc_[0-9a-f]{10}_[0-9a-f]{12}', handle):
            return [], None
        refs.contents.references[handle] = f'content-example-{index}'
        refs.contents.selectable.add(handle)
    projected = refs.tools(tools)
    if projected and 'allOf' in fields.get('content_source', {}):
        # The saved-item directory may only narrow the reviewed source using allOf.
        # Validate both examples including those per-document constraints below.
        expected = projected[0]['function']['parameters']['properties']['content_source']
        expected.setdefault('allOf', fields['content_source']['allOf'])
    return projected, refs


def projected_guide(spec, parameters):
    fields = parameters['properties']
    inline = 'draft' in fields
    editing = 'edit_instruction' in fields
    planned = set(fields) == {'plan_source'}
    if not (editing or planned or 'content_source' in fields):
        return None
    selectable = 'source_image_indices' in fields.get('content_source', {}).get('properties', {})
    projected = model_tools([spec.to_schema()], inline_image=inline or editing, single_image_edit=editing,
                            selectable_source_images=selectable, server_image_plan=planned)
    projected, refs = _public_projection(projected, fields)
    if not projected or projected[0]['function']['parameters'] != parameters:
        return None

    def checked(model, key, sample):
        def accepts(args):
            if key and set(args) != {key}:
                return False
            try:
                parsed = refs.decode(args) if refs else args
                model.model_validate(parsed[key] if key else parsed)
            except ValidationError:
                return False
            return True
        return _checked_sample(spec.name, parameters, None, sample, accepts=accepts)

    result = '受理后由页面展示进度和结果。合成引用不可用于实际调用。'
    example_id = _ID
    if editing and refs:
        if not refs.references:
            return None
        valid = dict(image_ref=next(iter(refs.references)), edit_instruction='背景改为白色，保留主体。')
        return checked(SingleImageEdit, None, Example(
            valid, dict(valid, edit_instruction=''), 'edit_instruction',
            '从当前目录选择用户指定的image_ref，示例不替用户选图。写明完整修改要求。', result))
    if editing:
        valid = dict(source_message_id=example_id, source_content_index=0, edit_instruction='背景改为白色，保留主体。')
        return checked(SingleImageEdit, None, Example(
            valid, dict(valid, source_content_index=-1), 'source_content_index',
            '从所选图片的真实引用复制消息定位，索引从0开始。', result))
    if planned:
        plan = dict(plan_id=example_id, revision=1, item_id='22222222-2222-4222-8222-222222222222')
        return checked(PlanSource, 'plan_source', Example(
            dict(plan_source=plan), dict(plan_source=dict(plan, revision=0)), 'plan_source.revision',
            '只复制已保存的策划条目引用。', result))

    image = spec.name == 'generate_image'
    reference = ImageContentReference if image else ContentReference
    condition = image_call_guidance(inline=inline) if image else '只传所选脚本的content_source。'
    source = dict(artifact_id='content-example', revision=1, item_index=1 if refs else 2)
    if refs:
        if not refs.contents.available():
            refs.contents.add(dict(artifact_id='content-example', revision=1))
        source = refs.contents.example(source)
        source.pop('revision')
        condition += '示例仅说明格式，不替用户选择稿件。按用户要求复制本轮真实content_ref和实际序号。'
    saved = dict(content_source=source)
    if image and refs and offered_argument_error(spec.name, saved, parameters, public=True):
        source['block_ids'] = ['example-prompt']
        condition += '按当前限制读取所选稿件并复制实际执行板块的block_ids，不得猜测。'
    options = dict(resolution='1K')
    guide = checked(reference, 'content_source', Example(
        saved, dict(content_source=dict(source, options=options)), 'content_source.options', condition, result))
    if guide and inline:
        new = dict(draft=dict(body='白底静物照，一支绿色铅笔。', options=options))
        mixed = checked(reference, 'content_source', Example(saved, {**saved, **new}, '$', condition, result))
        create = checked(InlineRequest, None, Example(
            new, dict(draft={}), 'draft', '只在创作全新单图时填写完整要求和明确规格。', result))
        if not mixed or not create:
            return None
        guide.update(mixed=mixed, create=create)
    return guide
