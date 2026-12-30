"""Derived action view shared by tool availability and completion checks.

No phase is persisted here. Reads, immutable content, approvals and native
receipts stay authoritative in their existing ledgers.
"""
import copy
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ActionView:
    reads: list = field(default_factory=list)
    revisions: list = field(default_factory=list)
    completion: dict | None = None
    items: tuple = ()


def evaluate(runtime, request, *, include_delivery=True, execution_check=None):
    from .request_resolution import binding, context
    from .completion import delivery_required, execution_required
    from .content_delivery import input_revision
    from .content_revision import pending_reads, saved_reference
    from .saved_image_revision import pending_execution
    from . import content_objects as co
    from services.handlers.chat.content_tools import semantic_context, semantic_intent
    from .delivery_evidence import read
    from .save_parameter_repair import read as read_repair, GUIDANCE, CONTINUATION_GUIDANCE
    repair = read_repair(runtime, request)
    if repair is not None and repair['status'] == 'ready':
        return ActionView(completion={'stage':'save_repair_required', 'next_tool':co.SAVE,
            'proposal_ref':repair['proposal_ref'],
            'message':CONTINUATION_GUIDANCE if repair.get('kind') == 'continuation' else GUIDANCE})
    observed = read(runtime, request)
    delivery = {**observed.generic, 'state': observed.state}
    if delivery['state'] == 'unconfirmed':
        return ActionView(completion={'stage': 'save_unconfirmed', 'next_tool': 'respond_without_execution' if observed.native_unconfirmed else co.SAVE,
            **delivery, 'message': '保存提案或旧版交付范围尚未核实。保留已有稿件，核验原调用与当前版本；不要重新创作或另存已保存内容。'})
    if delivery.get('remaining_items') and delivery['state'] == 'open':
        return ActionView(completion={'stage': 'author_required', 'next_tool': co.SAVE, **delivery})
    if include_delivery and delivery['state'] == 'open':
        return ActionView(completion={'stage': 'delivery_open', 'next_tool': 'respond_without_execution',
            **delivery, 'message': '稿件已保存，本轮文字交付尚未关闭。继续保存剩余内容，或用finish_delivery引用全部已存稿件结束；不要重新保存已交付正文。'})
    # Only completion callers check independent deliveries outside the selected action.
    def execution(*, selected_action=False):
        if execution_check is not None:
            return execution_check()
        if selected_action:
            return execution_required(runtime, request)

    selected = binding(runtime)
    if not selected:
        return ActionView(completion=execution())
    valid = (context(runtime) is not None and selected.get('status') == 'resolved'
        and selected.get('input_revision') == input_revision(runtime, request)
        and getattr(runtime, 'task_image_completion', None) is None)
    target = selected['target']
    if (valid and target['kind'] != 'content' and delivery['state'] == 'missing'
            and delivery_required(runtime, request, 'document', selected_action={'write', 'write_then_submit_images'})):
        return ActionView(completion={'stage': 'author_required', 'next_tool': co.SAVE,
            'message': ('本次要求的新稿尚未完整保存。按本轮保存工具提供的参数提交原稿，'
                        '单段用text，多稿用document.items。若提供method_skill_id，从候选中选择本稿采用的方法。'
                        '只有用户或已选方法明确设置后续等待条件时才填写confirmation，普通选稿不新增确认。')})
    if target['kind'] != 'content':
        return ActionView(completion=execution(selected_action=True))
    intent = semantic_intent(request, runtime)
    frame = semantic_context(request, runtime)
    revised = saved_reference(runtime, request, target)
    reads = [] if revised else pending_reads(runtime, request)
    revisions = [] if revised else pending_execution(runtime, request)
    affected = {row['content_source']['item_index'] for row in revisions}
    unread = {row['content_source']['item_index'] for row in reads}
    items = tuple({'item_index': index, 'stage': ('read_required' if index in unread and index in affected else
        'revision_required' if index in affected else 'ready')} for index in target['item_indices'])
    if not valid or intent not in {'write', 'write_then_submit_images', 'execute_saved', 'repeat'}:
        return ActionView(reads, revisions, execution(), items)
    if revised is None and (intent in {'write', 'write_then_submit_images'} or revisions):
        return ActionView(reads, revisions, {'stage': 'read_required' if reads else 'revision_required',
            'next_tool': 'read_conversation_text' if reads else co.SAVE,
            'read_calls': [{'tool': 'read_conversation_text', 'arguments': args} for args in reads],
            'target': copy.deepcopy(target), 'items': revisions,
            'message': '所选旧稿尚未按本次要求保存新版本，不能声称已保存或已出图。'}, items)
    from .content_source import state_for
    from .item_confirmation import directive
    source = revised or {'artifact_id': target['artifact_id'], 'item_index': target['item_indices'][0]}
    state = state_for(runtime, source)
    waiting = set()
    if state is not None:
        group = next((g for g in co.catalog(state, for_model=True) if g['artifact_id'] == source['artifact_id']), {})
        waiting = {i['item_index'] for i in group.get('items', ()) if i.get('awaiting_confirmation')}
    approved = set(directive(request, runtime).approved)
    items = tuple({**item, 'stage': 'waiting_confirmation'} if item['stage'] == 'ready'
        and item['item_index'] in waiting - approved else item for item in items)
    if (intent == 'write' or waiting.intersection(target['item_indices']) - approved
            or frame and (frame.media.wait_all or frame.media.wait_for) and not frame.media.approved):
        return ActionView(reads, revisions, execution(), items)
    pending = execution(selected_action=True)
    if not pending or pending.get('next_tool') != 'generate_image':
        return ActionView(reads, revisions, pending, items)
    return ActionView(reads, revisions, {**pending,
        'content_source': revised or {'artifact_id': target['artifact_id'], 'item_index': target['item_indices'][0]},
        'target': copy.deepcopy(target)}, items)
