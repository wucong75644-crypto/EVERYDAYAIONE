"""Model-visible routing format and bounded repairs; no business authorization."""
import copy
import json

from services.tools.argument_validation import _issues, decode_tool_arguments


class WorkflowArgumentsError(ValueError):
    def __init__(self, issues):
        self.issues = issues[:16]
        super().__init__('IMAGE_WORKFLOW_ARGUMENTS_INVALID')


def rejection(issues, parameters):
    context = parameters['properties']['request_context']['properties']
    details = []
    for issue in issues[:16]:
        issue = dict(issue)
        field = issue['path'].removeprefix('$.') if isinstance(issue['path'], str) else None
        if field in context:
            issue['reason'] += f'；该字段只能填写在 request_context.{field}'
        details.append(issue)
    return {'kind': 'unavailable', 'rejection': {
        'code': 'IMAGE_WORKFLOW_ARGUMENTS_INVALID', 'issues': details,
        'allowed_fields': list(parameters['properties']),
        'recovery': {'action': 'repair_arguments', 'source': 'current_tool_schema'},
        'message': '本次路由未采用，不是用户信息不足。按本次工具JSON及完整案例修正原调用；'
            '保留用户要求、所选目标和等待条件，不改变业务意图。对象、数组不能写成JSON字符串。'}}


def normalize(arguments):
    """Retain existing documented defaults, never relocate/drop unknown fields."""
    from services.task_execution.image_completion_policy import advisory_scope
    args = copy.deepcopy(arguments)
    if not isinstance(args, dict):
        return args
    count = args.get('image_count')
    if isinstance(count, str) and count.isascii() and count.isdecimal():
        args['image_count'] = int(count)
    frame = args.get('request_context')
    if isinstance(frame, dict):
        for key in ('size', 'media'):
            if key in frame and frame[key] is None:
                frame[key] = {}
        if 'image_completion_scope' in frame:
            scope = advisory_scope(frame['image_completion_scope'])
            frame['image_completion_scope'] = scope.model_dump(mode='json') if scope else None
    return args


def decode(payload, parameters, *, unknown_scope_fallback=False):
    choices = payload.get('choices') if isinstance(payload, dict) else None
    message = choices[0].get('message') if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    calls = message.get('tool_calls') if isinstance(message, dict) else None
    function = calls[0].get('function') if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict) else None
    if not isinstance(function, dict) or function.get('name') != 'select_image_workflow':
        raise WorkflowArgumentsError([{'path': '$.tool_calls', 'reason': '必须且只能调用一次select_image_workflow'}])
    try:
        args = decode_tool_arguments(function.get('arguments'))
    except (ValueError, TypeError, RecursionError):
        raise WorkflowArgumentsError([{'path': '$', 'reason': '参数必须是合法JSON对象，字段不能重复，数值必须有限'}]) from None
    args = normalize(args)
    scope_required = any('image_completion_scope' in branch.get('properties', {}).get('request_context', {}).get('required', [])
        for rule in parameters.get('allOf', []) for branch in rule.get('anyOf', []))
    image_execution = (isinstance(args, dict) and args.get('kind') == 'ordinary_image'
        and args.get('intent') in {'generate', 'edit', 'execute_saved', 'repeat', 'write_then_submit_images'})
    if (scope_required and image_execution and isinstance(args.get('request_context'), dict)
            and 'image_completion_scope' in args['request_context'] and args['request_context']['image_completion_scope'] is None):
        args['request_context']['image_completion_scope'] = {'after_images': 'unknown', 'evidence': []}
    if (unknown_scope_fallback and isinstance(args, dict) and args.get('kind') == 'ordinary_image'
            and args.get('intent') in {'generate', 'edit', 'execute_saved', 'repeat', 'write_then_submit_images'}
            and isinstance(args.get('request_context'), dict)
            and 'image_completion_scope' not in args['request_context']):
        args['request_context']['image_completion_scope'] = {'after_images': 'unknown', 'evidence': []}
    issues = _issues(args, parameters, image_hints=False)
    if (scope_required and image_execution and isinstance(args.get('request_context'), dict)
            and 'image_completion_scope' not in args['request_context']):
        if issues:
            issues = [{'path': '$.request_context.image_completion_scope',
                       'reason': '必须明确图片发布后的terminal、continue或unknown；不能省略'}] + issues
    if issues:
        raise WorkflowArgumentsError(issues)
    return args


def examples(parameters, *, groups=(), encode=lambda value: value, chat_contract=None):
    """Full root calls, projected with the same reference boundary as the tool."""
    frame = {'size': {}, 'platform': None,
        'media': {'tool': None, 'wait_for': [], 'wait_all': False, 'approved': [], 'confirmation_only': False},
        'deliveries': [], 'materials': None, 'image_action': None, 'image_completion_scope': None,
        'target': {'kind': 'current', 'basis': 'current_input'}, 'focus': 'current_request'}
    base = {'kind': 'ordinary_image', 'mode': 'new', 'reuse_through_stage': 0,
        'intent': 'write', 'image_count': 3, 'request_context': frame}
    continued = copy.deepcopy(base)
    continued.update(intent='write_then_submit_images', image_count=1)
    continued['request_context']['image_completion_scope'] = {'after_images': 'continue', 'evidence': ['做好后再比较一下']}
    candidates = [(base, False), (continued, False)]
    for group in groups:
        source = (group.get('source_request') or {}).get('message_id')
        if not source or not group.get('items') or not group.get('revision'):
            continue
        saved = copy.deepcopy(base)
        saved.update(intent='execute_saved', image_count=None)
        saved['request_context'].update(focus='selected_target', target={
            'kind': 'content', 'basis': 'explicit_reference', 'artifact_id': group['artifact_id'],
            'revision': group['revision'], 'item_indices': [group['items'][0]['item_index']], 'source_message_id': source})
        if chat_contract is not None:
            saved['request_context']['image_completion_scope'] = {'after_images': 'terminal', 'evidence': ['第三个做成图']}
        candidates.append((saved, False))
        break
    # An edit example uses only image references actually offered this turn.
    target = parameters.get('$defs', {}).get('Target', {}).get('properties', {})
    handles = target.get('image_ref', {}).get('enum') or target.get('image_reference', {}).get('enum')
    if handles:
        edit = copy.deepcopy(base)
        edit.update(intent='edit', image_count=None)
        field = 'image_ref' if 'image_ref' in target else 'image_reference'
        edit['request_context'].update(target={'kind': 'image', 'basis': 'explicit_reference', field: handles[0]}, focus='selected_target')
        if chat_contract is not None:
            edit['request_context']['image_completion_scope'] = {'after_images': 'terminal', 'evidence': ['把背景换成浅蓝色']}
        candidates.append((edit, True))
        referenced = copy.deepcopy(base)
        reference = {field: handles[0]} if field == 'image_ref' else None
        if reference is not None:
            referenced['request_context']['materials'] = [{'reference': reference, 'role': '产品外形参考，按用户实际指定保留', 'usage': 'input'}]
            candidates.append((referenced, True))
    if chat_contract is not None:
        for scope, evidence in [('terminal', ['做一张新图']), ('unknown', [])]:
            terminal = copy.deepcopy(base)
            terminal.update(intent='generate', image_count=1)
            terminal['request_context']['image_completion_scope'] = {'after_images': scope, 'evidence': evidence}
            candidates.append((terminal, False))
    result = []
    for candidate, is_public in candidates:
        public = candidate if is_public else encode(candidate)
        if not _issues(public, parameters, image_hints=False):
            result.append(public)
    return result


def describe(tool, *, groups=(), encode=lambda value: value, chat_contract=None):
    function = tool['function']
    parameters = function['parameters']
    # Generic reference projection must not narrow this router's native nullable tool default.
    from services.task_execution.item_confirmation import MediaDirective
    parameters['$defs']['MediaDirective']['properties']['tool'] = MediaDirective.model_json_schema()['properties']['tool']
    parameters['properties']['image_count']['description'] = '方案项总数，优先填整数或null；后台仅保留ASCII十进制数字字符串的兼容处理。'
    if chat_contract is not None:
        chat_contract.route_schema(parameters)
        parameters['properties']['image_count']['description'] = (
            '写方案时为方案项总数；generate时为本次要求的新图张数。明确时填整数，无法确定填null，不从历史成图数量推断。')
    samples = examples(parameters, groups=groups, encode=encode, chat_contract=chat_contract)
    parameters['examples'] = samples
    function['description'] = (
        '解析当前要求，不执行任务。根对象只允许kind、mode、reuse_through_stage、intent、image_count、request_context。'
        '素材、规格、目标、确认条件与后续交付都位于request_context；'
        'request_context.materials为数组或null，request_context.image_completion_scope为对象或null。'
        '普通只写方案时image_completion_scope=null；实际出图后继续比较才填continue。'
        'size/media为null时后台按空对象默认处理；省略未指定的可选字段不新增要求。'
        '不在根对象重复填写内层字段，不把数组、对象写成JSON字符串。'
        '有明确的产品外观保留或参考要求时，按实际目录选择materials；不能照抄无素材示例中的null。'
        '以下为完整调用结构示例，选择与用户实际要求相符的形式；示例数量、内容、引用不代表用户选择：'
        + json.dumps(samples, ensure_ascii=False))
    if chat_contract is not None:
        function['description'] += (' 普通图片执行必须显式填写image_completion_scope：'
            '图片发布就是最后交付用terminal，发布后还有比较/分析等交付用continue，无法证明用unknown。'
            'evidence逐字引用本次用户要求；这个字段不批准执行，不取消等待条件。')
    return function['description']
