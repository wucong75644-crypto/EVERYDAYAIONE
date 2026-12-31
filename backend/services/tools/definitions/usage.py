"""Synthetic argument pairs tied to reviewed definitions. Never resolve sample targets."""
from dataclasses import dataclass
import json

from ..model_contracts import decode_model_arguments, offered_argument_error
from . import file_sandbox, general, media, skills, task


@dataclass(frozen=True)
class Example:
    valid: dict
    invalid: dict
    field: str
    condition: str
    returns: str


# Bind examples to their owner, not to a same-named replacement or a different action.
_OWNERS = {
    'restore_file': file_sandbox, 'agent_reach': general,
    'list_personal_skills_for_edit': skills, 'get_personal_skill_for_edit': skills,
    'generate_image': media, 'generate_video': media,
    'web_search': general, 'file_search': file_sandbox, 'code_execute': file_sandbox,
    'file_delete': file_sandbox, 'manage_scheduled_task': task, 'prepare_skill_draft': skills,
}


def _sample(name, action, parameters):
    if name == 'restore_file':
        return Example({'record_id': 3}, {'record_id': 'three'}, 'record_id',
                       '从可恢复候选中复制实际正整数记录号，不能使用文件展示序号。',
                       '须核对恢复回执，列出候选不等于已恢复')
    if name == 'list_personal_skills_for_edit':
        return Example({'query': '月报', 'limit': 5}, {'query': ['月报'], 'limit': 5}, 'query',
                       '使用单个检索字符串。仅列本人可编辑的条目，不自动选择同名项。', '候选及是否还有后页')
    if name == 'get_personal_skill_for_edit':
        return Example({'skill_key': 'monthly-report'}, {'skill_key': ['monthly-report']}, 'skill_key',
                       '使用候选的单个真实 skill_key，或用精确名称，两者仅填一项。', '当前方法及版本，读取不等于修改')
    if name == 'agent_reach' and action in {'auto', 'search'}:
        valid = dict(task='查找公开资料', action=action, query='古代印刷术')
        return Example(valid, dict(valid, query=[valid['query']]), 'query',
                       '仅提交获准公开检索的字符串，不以整个任务代替检索词。', '搜索候选，不能据此断言已阅读全文')
    if name == 'agent_reach' and action in {'create_comment', 'set_like'}:
        valid = dict(task='操作选中的帖子', platform='bilibili', action=action,
                     connection_id='00000000-0000-4000-8000-000000000001',
                     url='https://www.bilibili.com/video/BV1xx411c7mD')
        if action == 'set_like':
            return Example(dict(valid, liked=True), dict(valid, liked='yes'), 'liked',
                           '从当前授权账号和目标取得真实引用。点赞状态须为布尔值。', '只按回执报告状态，未确认结果不得重发')
        return Example(dict(valid, content='谢谢分享'), dict(valid, content=['谢谢分享']), 'content',
                       '使用实际选定账号与目标，正文须为已确认的单个字符串。', '确认、受理与最终发布分开核实')
    if name == 'generate_image':
        valid = dict(mode='text_to_image', prompt='白底静物照，一支绿色铅笔。')
        return Example(valid, dict(valid, mode='smart'), 'mode',
                       'mode 表示生成方式，不决定使用入口。纯提示词用 text_to_image，按原图生成用 image_to_image 并附真实图片引用。已有方案按本轮提供的引用执行。',
                       '受理回执不是图片完成，等待图片回传')
    if name == 'generate_video':
        valid = dict(prompt='固定镜头，树影缓慢掠过窗台。')
        return Example(valid, dict(prompt=['固定镜头']), 'prompt',
                       '单次提供完整画面与运动描述。', '受理后等待视频回传')
    if name == 'web_search':
        query = '查询2026年12月国家统计局官网发布的工业数据'
        return Example({'query': query}, {'q': query}, 'q', '完整保留日期、来源和查询条件。', '搜索结果、来源及未解决事项')
    if name == 'code_execute':
        code = "path = '报表/销售明细.csv'\nprint(sum(len(part) for part in pd.read_csv(path, chunksize=50000)))"
        valid = dict(code=code, description='分块统计销售明细数据行数')
        return Example(valid, dict(valid, code=[code]), 'code',
                       '代码须为单个字符串。替换为本轮实际可读的完整相对路径，不要传文件编号。',
                       '分块迭代到末尾后打印数据行数。提前结束或读取失败时不能声称已读全')
    if name == 'file_search':
        return Example({'keyword': '销售明细'}, {'keyword': ['销售明细']}, 'keyword',
                       'keyword 是文件名关键词字符串，不接收列表。',
                       '获准范围内的定位信息。命中表格不代表已读内容，文件名不能证明是汇总还是逐单明细。')
    if name == 'file_delete':
        field = 'file_ids'
        valid = next((row for row in parameters.get('examples', ()) if field in row), None)
        if not valid:
            return None
        return Example(valid, {field: 'invalid'}, field, '只使用实际提供的文件标识，示例不代表真实文件或授权。',
                       '须确认，按实际删除回执核实结果')
    if name == 'manage_scheduled_task':
        if action == 'create':
            definition = dict(name='每日提醒', prompt='提醒检查日程', schedule_type='daily', time_str='08:00')
            return Example(dict(action=action, definition=definition), dict(action=action, definition='每天八点'),
                           'definition', '执行内容与时间放在 definition 对象内；收件人放顶层。',
                           '先返回待确认表单，只有 applied 才表示生效')
        if action == 'update':
            valid = dict(action=action, task_id='a1b2c3d4', definition=dict(name='每日提醒'))
            return Example(valid, dict(valid, definition='每日提醒'), 'definition',
                           '用当前任务真实标识，只在 definition 对象中提供变更字段。', '核对 applied，提案不等于已变更')
        if action == 'list':
            return Example({'action': 'list'}, {'action': 1}, 'action', '无需指定任务。', '任务、时间、状态及短 ID')
        if action in {'pause', 'delete', 'resume'}:
            return Example({'action': action, 'task_id': 'a1b2c3d4'}, {'action': action, 'task_id': 1},
                           'task_id', 'task_id 或可唯一定位的 task_name，不能猜测。' +
                           {'delete': '删除必须确认。', 'resume': '只恢复已有任务。', 'pause': '暂停只影响后续执行。'}[action],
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
        elif name == 'agent_reach':
            from services.agent.agent_reach.contracts import ReachRequest
            ReachRequest.model_validate(decoded)
        elif name in {'get_personal_skill_for_edit', 'list_personal_skills_for_edit'}:
            from services.skills.chat_creation import PersonalSkillEditRequest, PersonalSkillQueryRequest
            model = PersonalSkillEditRequest if name == 'get_personal_skill_for_edit' else PersonalSkillQueryRequest
            model.model_validate(decoded)
        elif name == 'manage_scheduled_task':
            from services.scheduler.task_definition_input import validate_task_parameters
            validate_task_parameters(decoded, parameters)
        elif name == 'file_delete':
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


def checked_guide(name, action, parameters, *, version, version_of, projection=None):
    if name not in _OWNERS:
        return None
    # The owner's native schema can change between requests when settings change.
    reviewed = next(item for item in _OWNERS[name].build_specs() if item.name == name)
    if version_of(reviewed) != version:
        return None
    native = reviewed.to_schema()['function']['parameters']
    if projection and name in {'generate_image', 'generate_video'} and parameters != native:
        guide = projection(reviewed, parameters)
        if guide:
            return guide
    sample = _sample(name, action, native)
    if not sample:
        return None
    guide = _checked_sample(name, parameters, native, sample)
    if guide and name == 'file_search':
        filters = dict(path='上传/', file_pattern='*.csv')
        mixed = _checked_sample(name, parameters, native, Example(
            dict(filters, keyword='销售明细'), dict(filters, query='销售明细'), 'query',
            '按文件名检索用 keyword，不支持 query。可用 path 限目录、file_pattern 限格式。已知完整相对路径时可单传 path 区分同名文件。',
            '无匹配只针对本次范围和筛选条件。结果截断时可缩小目录或细化关键词，不能据此认定目标唯一。'))
        if mixed:
            guide['mixed'] = mixed
        path = '报表/销售明细.xlsx'
        for key, example in (
            ('path', Example({'path': path}, {'path': [path]}, 'path',
                             '完整相对路径用单个字符串，原样保留文件名。', '文件定位信息，不代表已读取表格内容')),
            ('query_correction', Example(sample.valid, {'query': sample.valid['keyword']}, 'query',
                                         '按名称搜索使用 keyword，不接受 query。', '仅在本次搜索范围内定位候选')),
        ):
            checked = _checked_sample(name, parameters, native, example)
            if checked:
                guide[key] = checked
    if guide and name == 'prepare_skill_draft':
        new = dict(name='两稿选用', description='根据素材提出两个可选方案。',
                   body='结合用户素材分项保存两份完整稿件，选定后再按要求执行。', intended_use='chat',
                   workflow_output_profile='content-blocks-v1')
        create = _checked_sample(name, parameters, native, Example(
            new, dict(new, task_modes='smart'), 'task_modes',
            '按当前需求新建省略 source_message_ids，由平台关联来源。在智能聊天中新建时可省略 task_modes。若指定入口，须传数组。处理图片不代表切换入口。',
            '只生成待确认候选，不会自动发布。'))
        if create:
            guide['create'] = create
    return guide


def _checked_sample(name, parameters, native, sample, *, accepts=None):
    rejection = offered_argument_error(name, sample.invalid, parameters, public=True)
    if not rejection or offered_argument_error(name, sample.valid, parameters, public=True):
        return None
    issue = json.loads(rejection)
    field = '$' if sample.field == '$' else '$.' + sample.field
    if not any(item['path'] == field for item in issue['issues']):
        return None
    if accepts is None:
        def accepts(args):
            return _native_accepts(name, args, native)
    if not accepts(sample.valid) or accepts(sample.invalid):
        return None
    return {'condition': sample.condition, 'returns': sample.returns,
            'examples': {'synthetic': True, 'valid': sample.valid,
                         'invalid': {'arguments': sample.invalid, 'field': sample.field,
                                     'code': issue['code'], 'submission_state': issue['submission_state'],
                                     'issues': issue['issues']}}}
