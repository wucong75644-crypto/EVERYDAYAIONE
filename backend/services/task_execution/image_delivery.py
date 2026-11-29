"""Read-only image delivery evidence shared by receipts and reply policy."""
import copy
from uuid import UUID


def result_kind(result, *, failed=False):
    execution = getattr(result, 'execution', None)
    if getattr(execution, 'status', None) == 'uncertain':
        return 'uncertain'
    metadata = getattr(result, 'metadata', {}) or {}
    if failed or getattr(result, 'is_failure', False):
        return 'rejected'
    if (metadata.get('reused') is True and metadata.get('completed') is True
            and metadata.get('task_id')):
        return 'delivered_existing'
    if metadata.get('accepted') is True and metadata.get('task_id'):
        return 'accepted'
    if metadata.get('accepted') is False:
        return 'rejected'
    return None


def current_effects(runtime, request):
    from .request_resolution import binding
    from .request_window import input_revision
    from .reducer import digest
    selected = binding(runtime)
    if selected is None or selected['input_revision'] != input_revision(runtime, request):
        return [], False
    state = getattr(runtime, 'task_execution_state', None)
    steps = {b.step_id for b in state.call_bindings if b.tool_name == 'generate_image'
             and b.input_sha256 == digest(sorted(getattr(runtime, 'task_direct_seen', ())))} if state else set()
    operations = [op for op in state.operations if op.step_id in steps
                  and str(op.owner_task_id) == selected['execution_task_id']] if state else []
    reused = bool(state and any(a.kind == 'image' and a.image_reuse is not None and a.step_id in steps
        and str(a.delivery_task_id) == selected['execution_task_id'] for a in state.artifacts))
    return operations, reused


def has_receipt(runtime, request):
    operations, reused = current_effects(runtime, request)
    return bool(reused or operations and all(
        op.status in {'accepted', 'completed'} and op.receipt_ref for op in operations))


def existing_part(part, reference):
    """Call only after the original image has passed native source checks."""
    result = copy.deepcopy(part)
    result.update(type='image', image_presentation='existing_image',
        source_message_id=str(reference['message_id']), source_content_index=reference['content_index'])
    return result


REPLY_GUIDANCE = (
    '图片状态由图片卡片展示，不必重复写受理清单。普通结果说明默认2—3句或少量短条目，'
    '先说明真实结果；有重要偏差时如实指出，并在必要时给出一项下一步建议。'
    '用户要求详细比较才展开，不逐项朗读内部检查过程，不强制推荐或追问。'
    '用用户认识的方案标题或自然指代，不向用户朗读image_ref、content_ref、内部编号和工具状态。'
    '已保存某种规格的稿件不等于已有该规格成图；只有对应已发布结果才能说该版本已经生成。'
    '图片生成成功不等于内容完全符合要求；没有实际核图不能声称细节完全一致。'
)


def project_existing_messages(db, messages, conversation_id):
    """Project old inline images only after verifying their original published message."""
    def original_generation(message):
        params = message.get('generation_params')
        return isinstance(params, dict) and (params.get('type') == 'image' or params.get('origin') == 'chat_image')

    candidates = [(m, i, p) for m in messages if m.get('role') == 'assistant'
        and not original_generation(m)
        for i, p in enumerate(m.get('content', ())) if p.get('type') == 'image'
        and p.get('task_id') and p.get('url') and not p.get('image_presentation') and not p.get('source_message_id')]
    task_ids = set()
    for _, _, part in candidates:
        try:
            task_ids.add(str(UUID(str(part['task_id']))))
        except ValueError:
            continue
    if not task_ids:
        return messages
    tasks = db.table('tasks').select('id,assistant_message_id').eq('conversation_id', conversation_id).eq(
        'type', 'image').eq('status', 'completed').in_('id', list(task_ids)).execute().data or []
    sources = {str(t['id']): str(t['assistant_message_id']) for t in tasks if t.get('assistant_message_id')}
    if not sources:
        return messages
    originals = db.table('messages').select('id,content').eq('conversation_id', conversation_id).eq(
        'role', 'assistant').eq('status', 'completed').in_('id', list(set(sources.values()))).execute().data or []
    from services.message_utils import parse_content
    originals = {str(m['id']): parse_content(m['content']) for m in originals}
    result = copy.deepcopy(messages)
    by_id = {m['id']: m for m in result}
    for m, index, part in candidates:
        source_id = sources.get(str(part['task_id']))
        matching = [(i, p) for i, p in enumerate(originals.get(source_id, ()))
            if p.get('type') == 'image' and not p.get('failed')
            and str(p.get('task_id')) == str(part['task_id']) and p.get('url') == part['url']]
        if len(matching) == 1:
            i, original = matching[0]
            by_id[m['id']]['content'][index] = existing_part(original, {'message_id': source_id, 'content_index': i})
    return result
