"""One material selection and execution ordering contract for authored image work."""
from __future__ import annotations

from .contracts import TaskError

GUIDANCE = ('新稿每个方案省略materials表示继承已确认的共享素材；显式数组是该方案完整选择，'
            '不再添加其他共享图，[]表示该方案无图。各方案独立。'
            '同图的不同role/usage完整保留；analysis不会取消同图input。'
            '执行时仅取input，同图稳定去重一次并保留全部执行用途；只写文字不等于素材只能analysis。'
            '当前编辑请求已明确的输入素材不能漏选或降为analysis；只供分析的素材不能改为input。'
            '冲突时仅纠正素材参数，保留正文；后台不会静默加图或删图。')


def identity(reference):
    if hasattr(reference, 'model_dump'):
        reference = reference.model_dump(mode='json', exclude_none=True)
    if reference.get('message_id') is not None and reference.get('content_index') is not None:
        return ('message', str(reference['message_id']), reference['content_index'])
    for key in ('resource_ref', 'file_id', 'asset_id'):
        if reference.get(key) is not None:
            return (key, reference[key])
    raise TaskError('CONTENT_MATERIAL_IDENTITY_REQUIRED')


def roles(values):
    result = '；'.join(dict.fromkeys(values))
    if not 1 <= len(result) <= 200:
        raise TaskError('CONTENT_MATERIAL_ROLE_TOO_LONG')
    return result


def select(item, defaults, *, provided=None):
    """Only omission inherits; explicit [] and explicit subsets are authoritative."""
    if provided is None:
        provided = 'materials' in item.model_fields_set
    return item.materials if provided else tuple(defaults or ())


def execution_inputs(materials):
    grouped = {}
    for material in materials:
        if material.usage != 'input':
            continue
        key = identity(material.reference)
        if key not in grouped:
            grouped[key] = (material.reference.model_dump(mode='json', exclude_none=True), [])
        grouped[key][1].append(material.role)
    return [{**reference, 'role': roles(names)} for reference, names in grouped.values()]


def check_authoring(item, candidates, context, *, requires_choice):
    """Keep confirmed roles and reject an unresolved image choice at save time."""
    permitted = {identity(image.reference) for image in candidates}
    selected = {identity(material.reference) for material in item.materials}
    if not selected <= permitted:
        raise TaskError('CONTENT_SOURCE_IMAGE_UNAVAILABLE')
    shared = (context.materials or ()) if context is not None else ()
    required = {identity(material.reference) for material in shared if material.usage == 'input'}
    analysis_only = {identity(material.reference) for material in shared if material.usage == 'analysis'} - required
    actual = {identity(material.reference) for material in item.materials if material.usage == 'input'}
    if required - actual or actual & analysis_only or (context is not None and (
            context.reference_usage == 'input' and not actual or context.reference_usage == 'analysis' and actual)):
        raise TaskError('CONTENT_AUTHOR_MATERIALS_REQUIRED')
    if (requires_choice and not selected and 'materials' not in item.model_fields_set
            and (context is None or context.reference_usage != 'analysis')):
        raise TaskError('CONTENT_AUTHOR_MATERIALS_REQUIRED')


def resolved_identity(reference):
    if all(reference.get(k) is not None for k in ('workspace_path', 'file_version', 'content_sha256')):
        return ('file', reference['workspace_path'], tuple(reference['file_version']), reference['content_sha256'])
    return identity(reference)


def resolved_inputs(references, arguments):
    """Deduplicate verified aliases before freezing a recipe and its canvas index."""
    result, positions, old_to_new, role_groups = [], {}, [], {}
    for reference in references:
        key = resolved_identity(reference)
        if key not in positions:
            positions[key] = len(result)
            result.append(dict(reference))
            role_groups[key] = [reference['role']] if reference.get('role') else []
        else:
            target = result[positions[key]]
            if reference.get('role'):
                role_groups[key].append(reference['role'])
            if role_groups[key]:
                target['role'] = roles(role_groups[key])
        old_to_new.append(positions[key])
    arguments = dict(arguments)
    size = arguments.get('size_requirement')
    if isinstance(size, dict) and size.get('reference_index') is not None:
        index = size['reference_index']
        if type(index) is not int or not 0 <= index < len(old_to_new):
            raise TaskError('IMAGE_SIZE_INVALID')
        arguments['size_requirement'] = {**size, 'reference_index': old_to_new[index]}
    return result, arguments


def normalization_enabled(state, call_id):
    """Unversioned frozen recipes retain the exact preparation they approved."""
    if state is None:
        return True
    if state.image_binding_version >= 2 and not state.model_directed:
        return False
    import json
    for artifact in state.artifacts:
        if artifact.source_call_id == call_id and 'image.direct.recipe' in artifact.validations:
            return json.loads(artifact.inline_text).get('material_binding_version') == 1
    return True


def require_edit_materials(materials, selected, resolver):
    """Enforce current edit constraints by verified identity, independent of aliases."""
    if not materials:
        return
    wanted = execution_inputs(materials)
    analysis = [{**m.reference.model_dump(mode='json', exclude_none=True), 'role':m.role}
                for m in materials if m.usage == 'analysis']
    required = {resolved_identity(r) for r in resolver.resolve(wanted)} if wanted else set()
    analysis_only = ({resolved_identity(r) for r in resolver.resolve(analysis)} if analysis else set()) - required
    actual = {resolved_identity(r) for r in selected}
    if required - actual or analysis_only & actual:
        error = TaskError('CONTENT_MATERIAL_SELECTION_CONFLICT')
        error.guidance = ('本次未派发。素材参数与当前编辑请求不一致：已确认的input图片不可漏选或降为analysis，'
                          '仅分析图片不可传给生图。对照当前请求素材目录纠正完整materials，原正文与规格保持不变。')
        raise error
