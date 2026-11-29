"""Reject explanation-only completion of an outstanding structured draft."""
from __future__ import annotations

from .content_delivery import KEY, input_revision
from . import content_objects as co

GUIDANCE = ('用户要求文字方案时，explanation不能代替交付。普通新稿直接交付完整正文，由后台登记；'
            '逐条素材/规格或后续等待条件使用本次提供的结构化分支，不新增执行授权。'
            '仅确有缺失资料或歧义时用clarification询问具体问题。普通解释、已有图片展示不受此要求影响。')


def check(runtime, request, arguments):
    from services.handlers.chat.content_tools import semantic_intent

    if arguments.get('purpose') != 'explanation':
        return None
    from .request_resolution import routing_incomplete, routing_recovery
    if routing_incomplete(runtime, request):
        revision = input_revision(runtime, request)
        previous = runtime.checkpoint_base.get(KEY) or {}
        count = (previous.get('control_rejections', 0) if previous.get('input_revision') == revision else 0) + 1
        runtime.checkpoint_base[KEY] = {**previous, 'input_revision': revision, 'control_rejections': count}
        result = {**routing_recovery(runtime), 'stopped': count >= 2}
        if result['stopped']:
            result['message'] = '这次未能完成动作和目标核实，尚未展示或提交新的图片；已完成的历史结果仍保留。'
        return result
    from .content_completion import phase, incomplete_text
    pending = phase(runtime, request)
    if pending is None and semantic_intent(request, runtime) != 'write':
        return None
    from .content_completion import progress
    delivered = progress(runtime, request)
    expected = delivered['expected_items']
    if pending is None and delivered['complete']:
        return None
    revision = input_revision(runtime, request)
    previous = runtime.checkpoint_base.get(KEY) or {}
    previous = previous if previous.get('input_revision') == revision else {}
    count = previous.get('control_rejections', 0) + 1
    runtime.checkpoint_base[KEY] = {**previous, 'input_revision': revision, 'control_rejections': count}
    stopped = count >= 2
    from .content_revision import public_fields
    pending = public_fields(runtime, pending) if pending else None
    return {'ok': False, 'accepted': False,
        'code': 'CONTENT_TEXT_DELIVERY_STOPPED' if stopped else 'CONTENT_TEXT_DELIVERY_REQUIRED',
        'message': (incomplete_text(pending) if pending else '本次方案尚未完整保存，未提交图片任务。') if stopped else GUIDANCE,
        **({'pending_action': pending} if pending else {}),
        'expected_items': expected, 'delivered_items': delivered['delivered_items'],
        'recovery': {**({'action': 'reply_full_text'} if pending and pending.get('next_action') == 'deliver_text'
                         else {'tool': pending.get('next_tool', co.SAVE) if pending else co.SAVE}), 'source': 'current_tool_schema',
                     'instruction': '当前未交齐。新稿可直接输出完整整组正文，后台登记；不要仅确认或声称已保存。'
                     '保留已交付的内容细节，按实际数量补齐；修订仍用当前修订分支及案例，不复制示例内容。'},
        'stopped': stopped}
