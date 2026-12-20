"""Current-input completion evidence for saved drafts, including before adoption.

The model chooses and authors. Only committed records and native receipts can
satisfy the already selected action; this module never selects or dispatches.
"""

def saved_revision(runtime, request, target):
    from .content_revision import saved_reference
    return saved_reference(runtime, request, target)


def phase(runtime, request, *, prepared=None, blocks=(), include_delivery=True):
    from .content_action import evaluate
    from .completion import execution_required
    return evaluate(runtime, request, include_delivery=include_delivery,
        execution_check=lambda: execution_required(runtime, request, prepared=prepared, blocks=blocks,
                                                    closing_text=not include_delivery)).completion


def incomplete_text(pending):
    if pending['stage'] == 'save_repair_required':
        return '已显示的原稿保留，保存修复尚未完成，不能作为已保存方案执行。'
    if pending['stage'] == 'save_unconfirmed':
        return '当前保存或交付范围尚未核实，已有稿件保留；不能将其当作未保存而重复提交。'
    if pending['stage'] == 'delivery_open':
        return '稿件已保存，交付收尾尚未全部完成。已保存内容保留，可接续关闭交付。'
    if pending['stage'] == 'execute_required':
        tool = pending.get('next_tool')
        if tool == 'generate_video':
            return '本次要求的视频尚未交付，已保存的稿件仍保留。'
        if tool == 'code_execute':
            return '本次要求的文件尚未交付，已保存的稿件仍保留。'
        covered = pending.get('covered_items', 0)
        if covered:
            return f'本次还有 {pending["remaining_items"]} 张图片未提交，其余任务请查看图片状态。'
        return '本次要求的图片尚未提交，已保存的稿件仍保留。'
    if pending['stage'] == 'author_required':
        return '本次方案尚未完整保存。'
    return '本次要求的稿件修订尚未保存成功。'
