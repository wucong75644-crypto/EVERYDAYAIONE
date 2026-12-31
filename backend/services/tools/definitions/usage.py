"""Synthetic argument pairs tied to reviewed definitions. Never resolve sample targets."""
from dataclasses import dataclass
import json

from ..model_contracts import decode_model_arguments, offered_argument_error
from . import file_sandbox, general, knowledge, media, skills, task


@dataclass(frozen=True)
class Example:
    valid: dict
    invalid: dict
    field: str
    condition: str
    returns: str


# Bind examples to their owner, not to a same-named replacement or a different action.
_KNOWLEDGE = {
    'knowledge_discover': (dict(query='退货说明'), 'query', '按问题查授权知识根，不能指定其他用户或空间。'),
    'knowledge_outline': (dict(root_handle='sample-root', limit=10), 'limit', '列一层目录，切换父节点不沿用旧游标。'),
    'knowledge_search': (dict(root_handle='sample-root', query='退货说明', mode='evidence'),
                         'query', '摘录用于定位，还需核对适用条件和正文。'),
    'knowledge_read': (dict(root_handle='sample-root', item_handles=['sample-item']),
                       'item_handles', '传节点句柄数组，附件另读，不把节点当原件复制。'),
    'knowledge_follow_reference': (dict(root_handle='sample-root', link_handle='sample-link'),
                                   'link_handle', '从已读来源的 links 复制真实关联句柄，不传任意对象 ID。'),
}

_OWNERS = {
    **dict.fromkeys(_KNOWLEDGE, knowledge), 'social_crawler': general,
    'restore_file': file_sandbox, 'agent_reach': general,
    'list_personal_skills_for_edit': skills, 'get_personal_skill_for_edit': skills,
    'generate_image': media, 'generate_video': media,
    'web_search': general, 'file_search': file_sandbox, 'code_execute': file_sandbox,
    'file_delete': file_sandbox, 'manage_scheduled_task': task, 'prepare_skill_draft': skills,
}


def _sample(name, action, parameters):
    if name in _KNOWLEDGE:
        from copy import deepcopy
        valid, field, purpose = _KNOWLEDGE[name]
        value = valid[field]
        bad = value[0] if isinstance(value, list) else [value]
        return Example(deepcopy(valid), deepcopy({**valid, field: bad}), field,
                       '仅按当前授权范围查询，句柄须来自当前快照的真实回执。', purpose)
    if name == 'social_crawler':
        valid = dict(platform='bili', keywords='装帧,印刷')
        return Example(valid, dict(valid, keywords=['装帧', '印刷']), 'keywords',
                       '仅按用户明确指定的平台发送可公开关键词，多个词用英文逗号分隔。',
                       '本次返回的结果可能不完整，未命中不能证明不存在。')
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
    if name == 'agent_reach' and action == 'list_connections':
        valid = dict(task='查看可用连接', action=action, platform='bilibili')
        return Example(valid, dict(valid, platform=['bilibili']), 'platform',
                       '按单个平台筛选本组织已授权的连接。', '连接清单不代表选定账号或授权写入。')
    if name == 'agent_reach' and action in {'read', 'transcript', 'read_comments'}:
        purpose = {'read': '读取视频简介', 'transcript': '读取第一分P字幕', 'read_comments': '读取视频评论'}[action]
        valid = dict(task=purpose, platform='bilibili', action=action, url='https://www.bilibili.com/video/BV1xx411c7mD')
        if action == 'read_comments':
            valid['connection_id'] = '00000000-0000-4000-8000-000000000001'
        return Example(valid, dict(valid, url=[valid['url']]), 'url',
                       '使用已核实的单个完整目标链接，账号须来自当前授权。', purpose + '，仅按回执报告覆盖范围。')
    if name == 'agent_reach' and action in {'create_post', 'upload_video'}:
        valid = dict(task='发布已确认的内容', action=action,
                     connection_id='00000000-0000-4000-8000-000000000001')
        if action == 'create_post':
            valid.update(platform='twitter', content='手工装帧过程记录')
            field = 'content'
        else:
            valid.update(platform='youtube', title='手工装帧', visibility='private', category_id=27,
                         media=[dict(role='video', name='装帧.mp4', resource_ref='fref1_synthetic')])
            field = 'media'
        return Example(valid, {**valid, field: valid[field][0] if field == 'media' else [valid[field]]}, field,
                       '仅演示参数格式。使用本轮明确选择的真实平台、授权连接与内容，素材须用真实签名引用。',
                       '等待操作者确认并核对最终回执，受理不代表完成，结果未知不重发。')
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
    if guide and name == 'code_execute':
        xlsx = dict(
            description='读取第二行是表头的首张表，核对数据范围',
            code="path = '报表/销售明细.xlsx'\n"
                 "df = pd.read_excel(path, sheet_name=0, header=1, nrows=None)\n"
                 "print(df.shape, df.columns.tolist())",
        )
        excel = _checked_sample(name, parameters, native, Example(
            xlsx, dict(xlsx, description=[xlsx['description']]), 'description',
            '按实际标题行调整 header。预置 pd 默认用 calamine，多表逐张核对。'
            'python_calamine 的 CalamineWorkbook 实例用 sheet_names，勿套用 openpyxl 的 sheetnames。'
            '不要给 read_excel 传 chunksize 或把预览当全表。',
            '行列数量和列名不能证明值完整，另核对尾部、空行、编号和合计。'))
        if excel:
            guide['excel'] = excel
        guide['usage_notes'] = [
            '仅预置 duckdb_excel_available 为真且首行是表头时可参考 '
            'duckdb.default_connection.execute("SELECT * FROM read_xlsx(?, header=true, stop_at_empty=false) LIMIT 5", [path]).fetchall()。'
            '这是预览。默认遇空行可能提前结束，核实类型推断与实际记录数。',
            'pdfplumber 逐页提取文字和表格，空文本不能证明扫描页为空。'
            'docx 分查 paragraphs 和 tables，pptx 逐页查 shapes，PIL.Image.open(path).size 只描述尺寸。',
            'JSONL 按行解析并定位坏行，不能将多行独立记录当作一个 JSON 文档。'
            '表格预览或图表不能证明明细已交付，以下载回执为准。',
            '遇到错误按实际异常核实变量和已完成操作。不要捕获异常只打印后宣称成功，也不要原样重放结果未确认的写入。',
        ]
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
