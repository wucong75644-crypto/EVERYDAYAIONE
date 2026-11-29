"""Ordinary-chat output decisions; existing receipt and completion checks own facts."""


def hold_narrative(*, route_pending, draft_pending, display_pending, image_reply,
                   verified_image_receipt, missing_delivery, video_pending):
    # Never publish a success narrative before the corresponding action/receipt.
    # Plain authoring has no pending draft here and can stream directly.
    return bool(route_pending or draft_pending or display_pending
                or image_reply and not verified_image_receipt
                or missing_delivery or video_pending)


def partial_notice(pending):
    from services.task_execution.content_completion import incomplete_text
    text = ('本次方案尚未完整交付，已经输出的内容仍保留。'
            if pending['stage'] == 'author_required' else incomplete_text(pending))
    return {'type': 'text', 'text': text, 'content_incomplete': True,
            'content_delivery_final': True, 'task_status': 'partial'}


async def stop_partial(runtime, prepared, blocks, totals, sink, *, pending,
                       checkpoint, turn, next_model_round, guard):
    from services.conversation_commands import SafePoint
    block = partial_notice(pending)
    blocks.append(block)
    totals.text += block['text']
    await sink.on_block(block)
    state = getattr(runtime, 'task_execution_state', None)
    if state is not None and state.status == 'active':
        from services.task_execution.model_bridge import commit_projection
        candidate = state.model_copy(update={'revision': state.revision + 1, 'status': 'partial'})
        await commit_projection(runtime=runtime, candidate=candidate, prepared=prepared, blocks=blocks,
            point=SafePoint.BEFORE_COMMIT, build_checkpoint=checkpoint, turn=turn,
            next_model_round=next_model_round, repeated_tool_call_guard=guard)
    else:
        await runtime.safe_point(SafePoint.AFTER_MODEL, replay_payload=checkpoint(
            prepared.messages, blocks, turn, next_model_round=next_model_round,
            repeated_tool_call_guard=guard))
