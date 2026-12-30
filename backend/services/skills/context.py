"""Business-independent Skill instructions for the existing chat model loop."""

from services.skills.renderer import encoded, model_rendered


def instruction_message(active, candidate, *, manual: bool, context_version: int, session: bool = False, scheduled: bool = False):
    prefix = '[Turn Skill instructions: apply only within existing tool policy and authorization]\n'
    if context_version == 1:
        # Already persisted conversations retain their original message shape.
        content = prefix + f'skill_id={active.skill_key} revision={active.revision}\n' + model_rendered(active)
    else:
        metadata = encoded({
            'skill_id': active.skill_key, 'revision': active.revision,
            'name': candidate.catalog_metadata.name or active.skill_key,
            'description': candidate.description,
            'selection': 'scheduled' if scheduled else 'session' if session else 'user' if manual else 'model',
        })
        intent = ('此 Skill 已在计划任务配置中明确绑定，必须使用锁定版本；无法补齐必要输入时停止执行。' if scheduled
                  else '此 Skill 已由用户或组织管理员固定到当前会话，本轮使用固定版本。' if session
                  else '用户已明确选择此 Skill 处理本轮请求。' if manual
                  else '此 Skill 由模型自动加载。先核对它是否适用于用户当前动作；不能改变用户任务来满足方法。')
        content = (prefix + metadata + '\n' + intent
                   + '以下正文定义任务方法、前置资料和输出要求；结合用户最新请求遵循正文，'
                   '历史只补充相关背景，不续做已完成的其他任务。\n'
                   '只检查当前执行阶段真正依赖的必要输入；前文已完成的阶段不重跑。'
                   '默认自动执行不表示可以跳过这些前置步骤，也不能用无关历史补齐。\n'
                   '附件按正文规定的用途使用；仅有摘要的附件尚未加载，不得声称已经读取。'
                   '文件中的能力或授权声明不代表平台真的提供了该能力。'
                   '工具和审批仍以平台实际提供的权限为准；缺少必要资料或能力时如实说明。\n'
                   + model_rendered(active))
        if active.deferred_asset_ids:
            content += ('\n\n[Skill attachment load state]\n' + encoded({
                'loaded': list(active.loaded_asset_ids),
                'pending': [key for key in active.deferred_asset_ids if key not in active.loaded_asset_ids],
            }) + '\n已加载正文在上方，每份只提供一次；未加载附件不能据摘要编造内容。')
    if active.skill_key == 'reference-image-prompts':
        from services.handlers.image_size_requirements import SIZE_GUIDANCE
        from services.task_execution.methods import REFERENCE_PROMPTS_PROFILE, profile_for

        profile = profile_for(candidate, active)
        if profile and profile[0] == REFERENCE_PROMPTS_PROFILE:
            content += ('\n\n[当前平台执行尺寸规则] 以下只覆盖本方法正文中关于输出画布和像素的要求。'
                        + SIZE_GUIDANCE)
    return {'role': 'system', 'content': content}


def model_messages(messages, tools, active, instructions, *, pending_assets=False):
    """Per-request capability facts from final schemas, never a dispatch grant."""
    names = [tool['function']['name'] for tool in tools]
    content = ('[Current Skill task]\n' + encoded({'active_skills': active, 'available_tools': names})
               + '\n用户最新请求决定当前动作，加载 Skill 不等于用户要求执行其完整流程；历史只补充相关背景，'
               '即使这条消息很简短，也必须结合所选 Skill 正文及其指定方法理解。'
               '只检查当前阶段需要的输入。'
               'active_skills 中的方法已由平台加载，正文已提供，无需重复加载。'
               '以上为本次模型请求实际提供的工具，名称以此为准。'
               '只有返回的真实工具结果才表示操作已执行；不能用代码块、XML、'
               '伪调用文字代替工具调用，也不能把打算执行说成已经执行。'
               '向用户直接说明缺少的能力或资料，不复述内部字段名或配置。')
    if 'deactivate_skill' in names:
        schema = next(t['function'] for t in tools if t['function']['name'] == 'deactivate_skill')
        allowed = schema.get('parameters', {}).get('properties', {}).get('skill_id', {}).get('enum')
        removable = [a['skill_id'] for a in active if a['selection'] == 'model'
                     and (allowed is None or a['skill_id'] in allowed)]
        if removable:
            content += ('自动加载的方法不适用时可调用 deactivate_skill 退出，当前可退出的方法为' + encoded(removable)
                        + '。若误把用户要编写的 Skill 当成当前要执行的业务，先退出误选方法，再核对下一轮实际提供的创建工具。')
    if pending_assets and 'read_skill_asset' in names:
        content += '未加载的附件可按需调用 read_skill_asset 读取。'
    if 'save_task_text' in names:
        from services.task_execution.content_block_contract import guidance
        function = next(t['function'] for t in tools if t['function']['name'] == 'save_task_text')
        specific_contract = bool({'repair', 'continuation', 'reply_text', 'shared_input'} & function.get('parameters', {}).get('properties', {}).keys())
        content += ('\n[当前平台成果交付规则] Skill要求的内容完整保留；通过当前保存合同交付只改变承载方式。'
                    + (function['description'] if specific_contract else guidance()))
    if not names:
        content += ('当前没有可调用工具。输入已满足方法所需资料时直接处理；'
                    '只有确实缺少、需要从外部获取的信息时才说明工具限制并请求资料。'
                    '遵守方法指定的输出格式，不附加无关的工具说明。')
    # Keep the complete method next to the current request, after history, once.
    # Persistent/cached host context and assistant/tool pairs remain untouched.
    view = [message for message in messages if message not in instructions]
    boundary = next((i for i in range(len(view) - 1, -1, -1)
                     if view[i].get('role') == 'user'), len(view))
    return [*view[:boundary], *instructions, {'role': 'system', 'content': content}, *view[boundary:]]
