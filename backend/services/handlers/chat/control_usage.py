"""Pure, synthetic argument checks for already-offered host controls."""
from services.tools.definitions.usage import Example, _checked_sample
from services.tools.model_contracts import offered_argument_error


def _control_input(name, parameters):
    """Return the native parser and a sample. Never resolve a target or choose a live ID."""
    from services.task_execution.controller import CONTROL_INPUTS
    from .content_tools import DISCOVERY_SCHEMA, READ_SCHEMA

    if name == 'find_available_tools':
        return DISCOVERY_SCHEMA, {'mode': 'browse'}, 'mode', '仅浏览当前可见分类，不加载或执行候选。'
    if name == 'read_conversation_text':
        if 'list_tool_steps' in parameters.get('properties', {}):
            return (READ_SCHEMA, {'list_tool_steps': True}, 'list_tool_steps',
                    '仅核对所列历史消息的工具步骤，按消息时间与轮内序号定位。调用返回不证明业务成功。')
        return READ_SCHEMA, {'list_images': True}, 'list_images', '仅定位图片，未核图或交付。'
    if name == 'list_conversation_images':
        from services.task_execution.image_history import ListImages
        return ListImages, {'limit': 5}, 'limit', '仅列当前页，后续按本轮游标读取。'
    if name == 'resolve_request_target':
        from services.task_execution.action_target_contract import selection_examples
        from services.task_execution.request_resolution import selection_schema
        # Scoped tools may remove examples. Never pick a live ID from the offer.
        for sample in selection_examples():
            if sample in parameters.get('examples', ()):
                return selection_schema(), sample, 'intent', '沿用真实读取回执的目标，仅明确动作，不执行业务。'
        return None
    if name == 'respond_without_execution':
        from services.task_execution.request_resolution import RESPONSE_SCHEMA
        return (RESPONSE_SCHEMA, dict(purpose='clarification', text='请选择要修改的稿件。'),
                'purpose', '目标确实不明确时才澄清并结束当前轮次，不代表已执行业务。')
    if name == 'resume_task_execution':
        from services.task_execution.direct_loop import RESUME_SCHEMA
        return RESUME_SCHEMA, {'relation': 'continue'}, 'relation', '仅在用户明确继续同一目标时接回，不重发原操作。'
    if name in {'activate_skill', 'deactivate_skill', 'read_skill_asset'}:
        from services.skills.runtime import ACTIVATE_SKILL_SCHEMA, DEACTIVATE_SKILL_SCHEMA, READ_SKILL_ASSET_SCHEMA
        if 'enum' in parameters.get('properties', {}).get('skill_id', {}):
            return None
        valid = {'skill_id': 'sample-method'}
        if name == 'read_skill_asset':
            return (READ_SKILL_ASSET_SCHEMA, dict(valid, asset_id='sample-asset'), 'asset_id',
                    '只读已激活方法的真实附件，完整正文在下一轮提供。')
        if name == 'activate_skill':
            return ACTIVATE_SKILL_SCHEMA, valid, 'skill_id', '只激活当前可选方法，不能用名称代替稳定 ID。'
        return DEACTIVATE_SKILL_SCHEMA, valid, 'skill_id', '只退出可退出的自动方法，不能覆盖用户固定选择。'
    if name == 'start_task_execution':
        from services.task_execution.bootstrap import StartTaskInput
        return (StartTaskInput, dict(action='plan', applicable_method_ids=[], requirements=[
            dict(id='summary', artifact_kind='text', description='整理摘要', evidence=['整理摘要'])]),
            'requirements', '仅按真实原文提案，不产生执行授权。')
    if name == 'propose_task_revision':
        from services.task_execution.requirement_changes import RevisionProposal
        return (RevisionProposal, dict(relation='continue', evidence=['继续原任务']),
                'evidence', '只引用真实追加原文，需后续核对。')
    if 'expected_revision' not in parameters.get('properties', {}):
        if name == 'update_task_plan':
            from services.task_execution.model_directed import WorkingPlanUpdate
            return (WorkingPlanUpdate, dict(steps=[dict(step='核对明细', status='pending')]),
                    'steps', '登记本轮计划，不能代替实际交付或授权。')
        if name == 'save_task_text' and parameters.get('x-content-profile') == 'content-blocks-v1':
            from services.task_execution.content_objects import SaveContent
            from services.task_execution.content_block_contract import examples, revision_examples
            # Reuse a reviewed synthetic projection only. The live examples can
            # also contain real material references or a different continuation.
            revision = 'text' not in parameters['properties']
            for execute in (False, True):
                if revision:
                    sample = dict(revision_examples()[0], delivery_complete=True, continue_execution=execute)
                else:
                    sample = examples(execution_requested=execute)[0]
                if sample in parameters.get('examples', ()):
                    return (SaveContent, sample, 'updates' if revision else 'document',
                            '仅按当前原文保存或修订。继续执行时仍需按真实要求调用对应工具。')
        return None

    if name not in CONTROL_INPUTS:
        return None
    # Revision and IDs are placeholders, never copied from a user's task.
    args = dict(expected_revision=2)
    if name in {'read_task_write_result', 'read_task_scheduled_result', 'read_task_code_result',
                'import_task_receipt', 'import_task_code_result'}:
        args.update(operation_id='a' * 64)
        if name == 'import_task_code_result':
            args.update(kind='text')
    elif name in {'read_task_text', 'review_task_plan', 'read_task_result'}:
        args.update(artifact_id='sample-artifact')
    elif name == 'find_task_text':
        args.update(limit=5)
    elif name == 'update_task_plan':
        args.update(steps=[dict(id='summary', title='整理摘要', requirement_ids=['summary'])])
    elif name == 'save_task_text':
        args.update(step_id='summary', text='本周完成了样品检查。')
    elif name == 'complete_task_step':
        args.update(step_id='summary', artifact_ids=['sample-artifact'])
    elif name == 'reuse_task_text':
        args.update(step_id='summary', source_logical_task_id='00000000-0000-4000-8000-000000000001',
                    source_artifact_id='sample-artifact')
    elif name == 'reuse_task_image':
        args.update(arguments=dict(mode='text_to_image', prompt='米白色笔记本置于窗边', aspect_ratio='1:1'))
        return (CONTROL_INPUTS[name], args, 'arguments',
                '仅示范原稿无参考图时的参数结构。复制目标条目完整参数，只有真实回执能证明复用。')
    elif name == 'bind_task_image_sources':
        args.update(planning_artifact_id='sample-plan', image_item_index=2, mode='text_to_image', references=[])
        return (CONTROL_INPUTS[name], args, 'image_item_index',
                '仅演示原稿确为文生图的形式。图生图须保留真实原图，绑定不会提交生成。')
    elif name == 'import_task_source':
        args.update(step_id='summary', kind='legacy_message', source_id='00000000-0000-4000-8000-000000000001')
        return (CONTROL_INPUTS[name], args, 'source_id',
                '仅限已有授权的历史来源，须使用真实来源编号。查询示例不会读取或导入历史内容。')
    elif name == 'import_task_result':
        args.update(step_id='summary', tool_call_id='sample-call')
    else:
        return None
    return (CONTROL_INPUTS[name], args, 'expected_revision',
            '按当前任务版本和真实引用核对回执。操作编号、成果编号与调用编号不能互换。')


def checked_control_guide(name, parameters):
    case = _control_input(name, parameters)
    if not case:
        return None
    native, valid, field, outcome = case
    value = valid[field]
    if isinstance(value, list):
        invalid_value = value[0]  # A single object where an array is required.
    elif isinstance(value, (int, bool)):
        invalid_value = str(value)
    else:
        invalid_value = [value]
    invalid = {**valid, field: invalid_value}
    example = Example(valid, invalid, field, '仅演示格式。示例中的编号、版本和原文必须替换，示例不授予权限。', outcome)

    def accepts(args):
        if name == 'find_available_tools':
            from .content_tools import lookup_error
            return lookup_error(args) is None
        if isinstance(native, dict):
            return offered_argument_error(name, args, native['function']['parameters']) is None
        try:
            native.model_validate(args)
            if name == 'reuse_task_image':
                from services.tools.argument_validation import validate_model_image_arguments
                from services.tools.definitions.media import build_specs
                image = next((spec for spec in build_specs() if spec.name == 'generate_image'), None)
                validate_model_image_arguments(image, args['arguments'])
        except ValueError:
            return False
        return True

    return _checked_sample(name, parameters, None, example, accepts=accepts)
