"""Reject explanation-only completion of an outstanding structured draft."""
from __future__ import annotations

from .content_delivery import KEY, input_revision
from . import content_objects as co

GUIDANCE = ('用户要求文字方案时，explanation不能代替交付。未保存时通过save_task_text保存完整方案和等待条件；'
            '已保存但delivery.state=open时继续剩余内容或用finish_delivery引用全部saved_sources收尾，不重新保存已交付正文；'
            '仅确有缺失资料或歧义时用clarification询问具体问题。普通解释、已有图片展示不受此要求影响。')


def check(runtime, request, arguments):
    from services.handlers.chat.content_tools import semantic_intent

    if arguments.get('purpose') != 'explanation':
        return None
    from .content_completion import phase, incomplete_text
    pending = phase(runtime, request)
    from .request_resolution import binding
    if pending is None and (semantic_intent(request, runtime) != 'write'
                            or (binding(runtime) or {}).get('proposal')):
        return None
    from .delivery_evidence import read
    observed = read(runtime, request)
    delivery = {**observed.generic, 'state': observed.state}
    delivered = delivery['saved_item_count']
    if pending is None and delivery['state'] == 'complete':
        return None
    if pending and pending['stage'] == 'delivery_open':
        return {'state': 'delivery_open', 'message': pending['message'], 'pending_action': pending,
                'delivery': delivery, 'stopped': False}
    revision = input_revision(runtime, request)
    previous = runtime.checkpoint_base.get(KEY) or {}
    previous = previous if previous.get('input_revision') == revision else {}
    count = previous.get('control_rejections', 0) + 1
    runtime.checkpoint_base[KEY] = {**previous, 'input_revision': revision, 'control_rejections': count}
    stopped = count >= 2
    from .content_revision import public_fields
    pending = public_fields(runtime, pending) if pending else None
    message = ((incomplete_text(pending) if pending else '本次方案尚未完整保存。')
               if stopped else GUIDANCE)
    if observed.native_unconfirmed and pending:
        message = pending['message']
    return {'ok': False, 'accepted': False,
        'code': 'CONTENT_TEXT_DELIVERY_STOPPED' if stopped else 'CONTENT_TEXT_DELIVERY_REQUIRED',
        'message': message,
        **({'pending_action': pending} if pending else {}),
        'delivered_items': delivered,
        'recovery': {'tool': pending['next_tool'] if pending else co.SAVE, 'source': 'current_tool_schema',
                     'instruction': ('保留原计划和原调用，核实已有来源；不要重新策划、创作或另存正文。'
                                     if observed.native_unconfirmed else
                                     '使用当前新建或修订分支及其JSON案例；按真实要求填写，不复制示例内容。')},
        'stopped': stopped}
