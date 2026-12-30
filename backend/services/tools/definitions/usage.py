"""Synthetic argument pairs tied to reviewed definitions. Never resolve sample targets."""
from dataclasses import dataclass
from functools import cache
import json

from ..model_contracts import decode_model_arguments, offered_argument_error
from . import file_sandbox, general, skills, task


@dataclass(frozen=True)
class Example:
    valid: dict
    invalid: dict
    field: str
    condition: str
    returns: str


# Bind examples to their owner, not to a same-named replacement or a different action.
_OWNERS = {
    'web_search': general, 'file_search': file_sandbox, 'file_analyze': file_sandbox,
    'file_delete': file_sandbox, 'manage_scheduled_task': task, 'prepare_skill_draft': skills,
}


@cache
def _reviewed_spec(name, version_of):
    # Bounded to the definitions above. Never cache runtime permissions or samples.
    spec = next(item for item in _OWNERS[name].build_specs() if item.name == name)
    return spec, version_of(spec)


def _sample(name, action, parameters):
    if name == 'web_search':
        query = '查询2026年12月国家统计局官网发布的工业数据'
        return Example({'query': query}, {'q': query}, 'q', '完整保留日期、来源和查询条件。', '搜索结果、来源及未解决事项')
    if name == 'file_search':
        return Example({'keyword': '销售明细'}, {'keyword': ['销售明细']}, 'keyword',
                       '按文件名定位。例如销售月报提供汇总，销售明细可含逐单数据，范围以内容为准。', '可见文件及定位信息')
    if name in {'file_analyze', 'file_delete'}:
        field = 'file_id' if name == 'file_analyze' else 'file_ids'
        valid = next((row for row in parameters.get('examples', ()) if field in row), None)
        if not valid:
            return None
        return Example(valid, {field: 'invalid'}, field, '只使用实际提供的文件标识，示例不代表真实文件或授权。',
                       '数据结构及治理结果。例如可据新明细生成月报，或复用同版本同范围的已有月报' if name == 'file_analyze' else '须确认，按实际删除回执核实结果')
    if name == 'manage_scheduled_task':
        if action == 'list':
            return Example({'action': 'list'}, {'action': 1}, 'action', '无需指定任务。', '任务、时间、状态及短 ID')
        if action in {'pause', 'delete'}:
            return Example({'action': action, 'task_id': 'a1b2c3d4'}, {'action': action, 'task_id': 1},
                           'task_id', 'task_id 或可唯一定位的 task_name，不能猜测。' +
                           ('删除必须确认。' if action == 'delete' else '暂停只影响后续执行。'),
                           '提案或变更回执，只有 applied 表示生效')
    if name == 'prepare_skill_draft':
        edit = dict(name='月度汇总', description='按月汇总示例数据', body='按月份汇总明细并标注来源。',
                    target_package_id='00000000-0000-4000-8000-000000000001',
                    expected_target_revision='v1', expected_target_draft_version=0)
        return Example(edit, dict(edit, expected_target_draft_version='v0'), 'expected_target_draft_version',
                       '个人更新沿用读取回执的三项同名字段，无草稿时版本为整数 0。新建时省略这三项。',
                       '待确认候选，未保存或发布')


def _native_accepts(name, args, parameters):
    """Run isolated parsing, including failures rejected earlier by the public schema."""
    decoded = decode_model_arguments(name, json.dumps(args, ensure_ascii=False))
    try:
        if name == 'prepare_skill_draft':
            from services.skills.chat_creation import ChatSkillCandidate
            ChatSkillCandidate.model_validate(decoded)
        elif name == 'manage_scheduled_task':
            from services.scheduler.task_definition_input import validate_task_parameters
            validate_task_parameters(decoded, parameters)
        elif name in {'file_analyze', 'file_delete'}:
            from services.tools.file_calls import validate_selectors
            validate_selectors(decoded)
    except ValueError:
        return False
    if name in {'web_search', 'file_search'}:
        from services.agent.tool_args_validator import validate_tool_args
        tools = [{'function': {'name': name, 'parameters': parameters}}]
        parsed, error = validate_tool_args(name, decoded, tools, model_entrypoint=True)
        return error is None and parsed == args
    return offered_argument_error(name, decoded, parameters) is None


def checked_guide(name, action, parameters, *, version, version_of):
    if name not in _OWNERS:
        return None
    reviewed, approved_version = _reviewed_spec(name, version_of)
    if approved_version != version:
        return None
    native = reviewed.to_schema()['function']['parameters']
    sample = _sample(name, action, native)
    if not sample:
        return None
    rejection = offered_argument_error(name, sample.invalid, parameters, public=True)
    if not rejection or offered_argument_error(name, sample.valid, parameters, public=True):
        return None
    issue = json.loads(rejection)
    field = '$.' + sample.field
    if not any(item['path'] == field for item in issue['issues']):
        return None
    if not _native_accepts(name, sample.valid, native) or _native_accepts(name, sample.invalid, native):
        return None
    return {'condition': sample.condition, 'returns': sample.returns,
            'examples': {'synthetic': True, 'valid': sample.valid,
                         'invalid': {'arguments': sample.invalid, 'field': sample.field,
                                     'code': issue['code'], 'submission_state': issue['submission_state'],
                                     'issues': issue['issues']}}}
