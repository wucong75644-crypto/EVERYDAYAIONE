"""Read-only recovery guidance. The host binds a receipt; a query cannot attest a state."""

from ..feedback import FEEDBACK, ModelArgumentError
from ..resource_access import FILE_ACTIONS


_INVALID = ModelArgumentError.code
_EXHAUSTED = 'MODEL_TOOL_ARGUMENT_REPAIR_EXHAUSTED'
_PUBLIC = {
    _INVALID: '模型参数未通过校验。',
    _EXHAUSTED: '参数纠错次数已用完，查例不会恢复次数。',
    'TOOL_NOT_OFFERED': '原调用未获得工具定义。可核对本轮实际提供的能力。',
}
_FILE = {
    'RESOURCE_CHANGED': '目标已变化，核对当前版本与原目标。',
    'RESOURCE_NOT_FOUND': '目标已失效或不存在，核对授权范围内的当前资源。',
    'RESOURCE_REFERENCE_INVALID': '引用无效，核对真实资源标识。',
    'RESOURCE_ACTION_DENIED': '当前授权不包含此操作，不能通过更换范围绕过。',
    'RESOURCE_AUTHORIZATION_EXPIRED': '资源授权已过期，需核实有效授权。',
    'RESOURCE_AUTHORIZATION_UNAVAILABLE': '无法核实当前资源授权。',
}
_ORDER = {
    'acceptance_unknown': '受理未知，需核实原单是否已受理。',
    'outcome_unknown': '最终结果未知，需核实原单执行结果。',
    'uncertain': '执行状态不确定，需核实原单受理情况和结果。',
    'accepted': '已受理，后续进度以原单为准。',
    'submitted': '已提交，尚需核实受理及执行结果。',
    'partial': '部分完成，区分已完成和未完成项，核对原单剩余范围。',
}
_MISSING = '暂无匹配案例，不能据此推断原调用状态。'


def _description(name, code):
    if code in FEEDBACK:
        return FEEDBACK[code][1]
    if name == 'file_analyze' and code == 'RESOURCE_TYPE_UNSUPPORTED':
        return '格式不支持。仅适用 Excel、CSV、TSV，核对原目标的格式，不凭扩展名替换用户文件。'
    if name in FILE_ACTIONS and code in _FILE:
        return _FILE[code]
    if name == 'save_task_text':
        return {
            'CONTENT_OBJECT_INVALID': '稿件保存字段不符合当前定义，未知字段不等于用户需求缺失。单段用 text，分项用 document。只按本轮允许的修正项处理。',
            'CONTENT_REPAIR_BODY_CHANGED': '保存稿与已展示正文不一致。保留已展示的原文，不得改写后冒充原稿执行。',
            'CONTENT_OUTPUT_INCOMPLETE': '输出未完整结束。只根据真实续写回执处理，不从片段推断已经保存。'
        }.get(code, _PUBLIC.get(code))
    return _PUBLIC.get(code)


def recovery_guide(usage, error_code, receipt, *, spec=None):
    """Expose only the reviewed public explanation and matching, revalidated examples."""
    page = {k: usage[k] for k in ('tool', 'action', 'status', 'version') if k in usage}
    page.update(ok=True, mode='recovery', matched=False, example_status='missing', guidance=_MISSING)
    reason = _description(usage['tool'], error_code)
    managed = getattr(spec, 'managed_read', None)
    if not reason and managed and usage['status'] == 'ready':
        case = spec.error_case(error_code)
        if case:
            page.update(example_status='verified', examples={'untrusted_data': True, **case})
            reason = '外部服务已审案例仅供核对，不能替代原请求条件。'
    if not reason:
        return page
    page['error_code'] = error_code
    if not receipt or receipt.get('code') != error_code:
        page['guidance'] = '未关联可核实的原调用。该错误标识的含义为「' + reason + '」不能据此推断本次状态或重发。'
        return page

    state = receipt.get('submission_state')
    if state not in {*_ORDER, 'not_started', 'not_dispatched', 'not_accepted', 'failed', 'confirmation_required'}:
        return page
    if state in {'not_started', 'not_dispatched'} and receipt.get('handler_started') is True:
        if state == 'not_dispatched' and receipt.get('business_stage') is True:
            page.update(matched=True, submission_state=state, guidance='处理器已运行，业务请求未派发。' + reason)
        return page
    page.update(matched=True, submission_state=state)
    if state in _ORDER:
        lookup = '当前无可核实的查单入口。'
        if receipt.get('lookup_available') is True:
            if spec is None:  # Legacy direct projection without a live catalog.
                from ..catalog import definition_registry
                spec = definition_registry().get(usage['tool'])
            if spec and spec.name == usage['tool'] and spec.lookup_guidance:
                lookup = spec.lookup_guidance
        page['guidance'] = _ORDER[state] + lookup + '不要重复提交。'
    elif state == 'confirmation_required':
        page['guidance'] = '等待明确确认，查询案例不代表批准。'
    elif state == 'not_accepted':
        page['guidance'] = '请求未受理，核对拒绝原因及实际提交条件。'
    elif state == 'failed':
        page['guidance'] = '执行失败，核对已有结果及实际影响。'
        if usage['tool'] == 'file_analyze' and error_code == 'TOOL_EXECUTION_FAILED':
            page['guidance'] += ('例如，已读到汇总表但无可合并明细时可核对工作表类型；实际读取失败时核对来源和可读性。'
                                 '缺少这些事实时不能断言空表或读取失败。')
    elif error_code == _INVALID:
        _argument_case(page, usage, receipt)
    else:
        page['guidance'] = reason + (FEEDBACK[error_code][2] if error_code in FEEDBACK else '')
    return page


def _argument_case(page, usage, receipt):
    if (receipt.get('recovery') or {}).get('action') == 'stop':
        page['guidance'] = '原调用已停止纠错，查例不会重新开启。'
        return
    if receipt.get('remaining') == 0:
        page['guidance'] = _PUBLIC[_EXHAUSTED]
        return
    page['guidance'] = '未派发。核对原错误字段与当前定义，保留用户原始条件。暂无匹配案例。'
    if usage['status'] != 'ready' or usage.get('example_status') != 'verified':
        return
    paths = {issue['path'] for issue in receipt.get('issues', ())}
    fields = receipt.get('argument_fields')
    matches = []
    # checked_guide returns the main pair plus named sibling pairs. Never
    # traverse schema examples or treat third-party data as reviewed cases.
    for case in (usage, *usage.values()):
        if not isinstance(case, dict) or case is usage.get('parameters'):
            continue
        examples = case.get('examples')
        if not isinstance(examples, dict) or examples.get('synthetic') is not True:
            continue
        invalid = examples.get('invalid')
        if not invalid or not case.get('condition'):
            continue
        path = '$' if invalid['field'] == '$' else '$.' + invalid['field']
        if invalid['code'] != page['error_code'] or path not in paths:
            continue
        if examples['valid'].get('action') != usage.get('action'):
            continue
        required = set(invalid['arguments'])
        if fields is not None and (not required <= fields or
                                   not fields - required <= usage['parameters'].get('properties', {}).keys()):
            continue
        matches.append((required, case))
    # Use a more specific case only if its fields subsume every alternative.
    best = [case for keys, case in matches if all(other <= keys for other, _ in matches)]
    if len(best) == 1 and (fields is not None or len(matches) == 1):
        page.update(example_status='verified', examples=best[0]['examples'],
                    guidance='未派发。合成案例仅供核对字段，保留用户原始条件。' + best[0]['condition'])
