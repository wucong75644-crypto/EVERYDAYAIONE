"""Model argument contracts derived from the tools offered for this turn."""

import json

from .argument_validation import _issues, argument_syntax_issue, decode_tool_arguments
from .feedback import ModelArgumentError


# Protocol validation precedes the dedicated connector and handler checks.
REVIEWED_MODEL_TOOLS = frozenset({
    'web_search', 'search_knowledge', 'social_crawler', 'agent_reach',
    'list_personal_skills_for_edit', 'get_personal_skill_for_edit', 'prepare_skill_draft',
    'knowledge_discover', 'knowledge_outline', 'knowledge_search',
    'knowledge_read', 'knowledge_follow_reference',
    'file_search', 'file_analyze', 'file_delete', 'restore_file', 'code_execute',
    'generate_video', 'manage_scheduled_task',
    'erp_agent', 'erp_analyze', 'erp_api_search', 'erp_info_query', 'erp_product_query', 'erp_trade_query',
    'erp_aftersales_query', 'erp_warehouse_query', 'erp_purchase_query',
    'erp_taobao_query', 'erp_execute', 'fetch_all_pages',
    'local_data', 'local_product_stats', 'local_stock_query', 'local_product_identify',
    'local_platform_map_query', 'local_compare_stats', 'local_shop_list',
    'local_warehouse_list', 'local_supplier_list',
})


def model_parameters(name, parameters):
    """Close the top-level model input without altering the canonical ToolSpec."""
    projected = {**parameters, 'additionalProperties': False}

    # Legacy helpers expose the original definitions. Fill only missing model
    # constraints, without reopening fields removed or narrowed for this turn.
    def constrain(key, **constraints):
        fields = projected.get('properties', {})
        if key in fields:
            projected['properties'] = {**fields, key: {**constraints, **fields[key]}}

    if name == 'social_crawler':
        constrain('keywords', pattern=r'[^,\s]')
        constrain('max_results', minimum=1, maximum=30, default=10)
        constrain('crawl_type', default='search')
    elif name == 'web_search':
        # The handler measures the trimmed query, including internal newlines.
        constrain('query', pattern=r'^\s*\S(?:[\s\S]{0,3998}\S)?\s*$')
    elif name == 'generate_video':
        constrain('prompt', pattern=r'\S')
    elif name == 'code_execute':
        constrain('code', minLength=1)
    elif name == 'search_knowledge':
        constrain('query', minLength=1)
    elif name in {'file_delete', 'file_analyze'}:
        from config.file_call_contract import selector_parameters
        projected = selector_parameters(name, projected)
    elif name in {'erp_agent', 'erp_analyze'}:
        # Both native handlers already accept query as a fallback for task.
        # Describe that compatibility without rewriting the recorded arguments.
        projected['properties'] = {
            **parameters['properties'],
            'query': {'type': 'string', 'description': '旧参数，省略 task 时用 query 传完整业务条件。优先使用 task。'},
        }
        projected['required'] = [key for key in parameters.get('required', ()) if key != 'task']
        projected['anyOf'] = [{'required': ['task']}, {'required': ['query']}]
    return projected


def offered_description(spec, context, policy, *, parameters=None):
    """Describe an eligible candidate, narrowing its fresh parameters only when requested."""
    return describe_offer(spec, context, policy.offered_actions(spec, context), parameters=parameters)


def describe_offer(spec, context, actions, *, parameters=None):
    """Use the same action projection for visible wording and search terms."""
    description = spec.schema['function'].get('description', '')
    if spec.policy_rules.optional_effects and (context.action_limit == 'read' or context.execution_mode == 'preflight'):
        for key, _, guidance in spec.policy_rules.optional_effects:
            if parameters is not None:
                parameters['properties'].pop(key, None)
            if guidance:
                description = description.replace(guidance, '')
    if actions is None:
        return description
    if not actions:
        return None
    if parameters is not None:
        action = parameters['properties'].get('action', {})
        allowed = action.get('enum', ())
        actions = {key: value for key, value in actions.items() if key in allowed}
        if not actions:
            return None
        action['enum'] = list(actions)
    if spec.policy_rules.action_rule == 'agent_reach':
        from .definitions.reach_schema import describe_actions
    else:
        from .definitions.task import describe_actions
    return describe_actions(description, actions, parameters)


def offered_schema(spec, context, policy):
    schema = spec.to_schema()
    if not (spec.policy_rules.action_rule or spec.policy_rules.optional_effects):
        return schema
    function = schema['function']
    description = offered_description(spec, context, policy, parameters=function['parameters'])
    if description is None:
        return None
    if description:
        function['description'] = description
    return schema


def narrow_read_offer(tool, registry, context, policy):
    """Retry and exact discovery may narrow a sampled definition, never add an option."""
    from copy import deepcopy

    function = tool.get('function') if isinstance(tool, dict) else None
    spec = registry.get(function.get('name')) if function else None
    if not spec or not (spec.policy_rules.optional_effects
                        or spec.policy_rules.action_rule in ('scheduled_task', 'agent_reach')):
        return tool
    narrowed = deepcopy(tool)
    current = narrowed['function']
    params = current.get('parameters')
    if not params or 'properties' not in params:
        return None
    description = offered_description(spec, context, policy, parameters=params)
    if description is None:
        return None
    # An expanded live policy cannot restore guidance for an option which
    # was absent from the sampled definition, or replace its own wording.
    if params == function['parameters']:
        return tool
    current['description'] = description
    return narrowed


def project_model_tool(tool):
    function = tool.get('function', {})
    name = function.get('name')
    if name not in REVIEWED_MODEL_TOOLS:
        return tool
    return {**tool, 'function': {**function, 'parameters': model_parameters(name, function['parameters'])}}


def model_argument_error(name, arguments, parameters):
    if name not in REVIEWED_MODEL_TOOLS or parameters is None:
        return None
    return offered_argument_error(name, arguments, model_parameters(name, parameters))


def offered_argument_error(name, arguments, parameters, *, input_type=None, public=False, native_arguments=None):
    validation_schema = parameters
    if name == 'generate_image' and not public:
        from services.task_execution.inline_image_action import validation_parameters, PreviousResultEdit
        validation_schema = validation_parameters(parameters, arguments)
        if validation_schema is not parameters:
            input_type = PreviousResultEdit
    issues = _issues(arguments, validation_schema, image_hints=False)
    if not issues and input_type is not None:
        if native_arguments is not None:
            arguments = native_arguments
        from pydantic import ValidationError

        try:
            input_type.model_validate(arguments['content_source'] if 'content_source' in arguments else arguments)
        except ValidationError as error:
            prefix = '$.content_source' if 'content_source' in arguments else '$'
            issues = [
                {'path': prefix + ''.join(f'.{part}' for part in detail['loc']), 'reason': detail['msg']}
                for detail in error.errors(include_input=False, include_url=False, include_context=False)[:12]
            ]
    if not issues:
        return None
    return _rejection(name, issues, parameters)


def decode_model_arguments(name, raw, parameters=None, *, strict=True, proposal=None, call=None):
    try:
        if strict:
            if proposal is not None and call is not None and call.get("name") == name:
                return decode_tool_arguments(raw, proposal=proposal, call=call)
            return decode_tool_arguments(raw)
        decoded = json.loads(raw) if raw else {}
        if not isinstance(decoded, dict):
            raise ValueError("Expected object")
        return decoded
    except (ValueError, TypeError, RecursionError) as exc:
        issue = argument_syntax_issue(raw, exc, include_path=False)
        raise ModelArgumentError(_rejection(name, [issue], parameters)) from exc


def _rejection(name, issues, parameters):
    guidance = '本次未执行。按本轮工具定义修正字段，保留用户明确给出的条件和目标。'
    if name == 'web_search':
        guidance += 'query 去除首尾空白后须为 1 至 4000 个字符，请完整保留搜索范围等条件。'
    if name == 'social_crawler':
        guidance += 'keywords 至少填写一个非空关键词，多个用英文逗号分隔。'
    if name == 'agent_reach' and any(issue['path'] == '$.url_ref' for issue in issues):
        guidance += 'url_ref 只能使用本轮登记的网页链接引用，不能使用工作区附件引用。'
    if name == 'read_conversation_text':
        from services.handlers.chat.content_tools import READ_MODE_GUIDANCE

        guidance += READ_MODE_GUIDANCE
    fields = (parameters or {}).get('properties', {})
    if name == 'generate_image' and 'content_source' in fields:
        from services.task_execution.content_objects import image_call_guidance
        if 'confirmation_proposal' in fields:
            from services.task_execution.item_confirmation import proposal_guidance
            guidance += proposal_guidance(fields['confirmation_proposal'])
        guidance += image_call_guidance(inline='draft' in fields)
    if name == 'generate_image' and 'edit_instruction' in (parameters or {}).get('properties', {}):
        from services.task_execution.inline_image_action import EDIT_GUIDANCE
        guidance += EDIT_GUIDANCE
    if name == 'generate_image' and any(issue['path'] in {'$.negative_prompt', '$.reference_images'} for issue in issues):
        guidance += ('若这些字段承载用户要求，使用当前工具支持的已保存方案、完整原文和真实图片引用来保留要求。'
                     '无法确定原图或保留条件时，请用户确认。')
    if name == 'generate_image' and any(
        issue['path'] in {'$.draft.materials', '$.materials'}
        or issue['path'].startswith(('$.draft.materials.', '$.draft.materials[', '$.materials.', '$.materials['))
        for issue in issues
    ):
        from services.task_execution.content_objects import MATERIAL_GUIDANCE

        guidance += MATERIAL_GUIDANCE
    return json.dumps({
        'code': 'MODEL_TOOL_ARGUMENTS_INVALID',
        'stage': 'validate',
        'submission_state': 'not_dispatched',
        'recovery': {'action': 'repair_arguments'},
        'issues': issues,
        'allowed_fields': list((parameters or {}).get('properties', ())),
        'message': guidance,
    }, ensure_ascii=False)
