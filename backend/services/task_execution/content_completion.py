"""Current-input completion evidence for saved drafts, including before adoption.

The model chooses and authors. Only committed records and native receipts can
satisfy the already selected action; this module never selects or dispatches.
"""

def progress(runtime, request, *, state=None):
    """Count only immutable deliveries linked by this input's existing journal."""
    from .content_delivery import KEY, input_revision
    from .request_window import action, projection
    from . import content_objects as co
    selected = action(runtime, request)
    raw = projection(runtime, request)
    expected = selected.image_count if selected is not None else raw.get('image_count')
    expected = expected if type(expected) is int and expected > 0 else None
    journal = (getattr(runtime, 'checkpoint_base', {}) or {}).get(KEY) or {}
    current = (journal.get('input_revision') == input_revision(runtime, request)
               and journal.get('owner_task_id') == str(runtime.task_id))
    ids = set(journal.get('artifact_ids', ())) | {journal.get('artifact_id')} if current else set()
    latest = {}
    for artifact in co.objects(state if state is not None else getattr(runtime, 'task_execution_state', None)):
        if artifact.id not in ids or str(artifact.delivery_task_id) != str(runtime.task_id):
            continue
        record = co.ContentRecord.model_validate_json(artifact.inline_text)
        if record.object_key not in latest or record.revision > latest[record.object_key].revision:
            latest[record.object_key] = record
    groups = [{item.model_dump_json() for item in record.document.items} for record in latest.values()]
    counts = [len(items) for items in groups]
    frame = raw.get('request_context') or {}
    visible_required = not (frame.get('deliveries') or frame.get('continue_delivery'))
    # A full corrected group supersedes a partial presentation for completeness,
    # without deleting the previously delivered original or its historical identity.
    delivered = expected if expected in counts else len(set().union(*groups))
    return {'expected_items': expected, 'delivered_items': delivered,
        'complete': bool(current and journal.get('phase') == 'committed'
            and journal.get('delivery_complete') is not False
            and (not visible_required or journal.get('projected') is not False) and counts
            and (expected is None or delivered == expected))}


def saved_revision(runtime, request, target):
    from .content_revision import saved_reference
    return saved_reference(runtime, request, target)


def phase(runtime, request):
    from .content_action import evaluate
    return evaluate(runtime, request).completion


def incomplete_text(pending):
    if pending['stage'] == 'execute_required':
        return '本次要求的图片尚未提交，已保存的稿件仍保留。'
    if pending['stage'] == 'author_required':
        return '本次方案尚未完整保存，未提交图片任务。'
    return '本次要求的稿件修订尚未保存成功，没有提交新的图片任务。'
