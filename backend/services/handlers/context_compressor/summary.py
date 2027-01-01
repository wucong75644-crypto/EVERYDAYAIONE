"""层5: 循环内 LLM 摘要（触发式）

超阈值时调便宜模型把旧轮次消息压缩为结构化摘要。
"""

from typing import Any, Dict, List

from loguru import logger

from services.handlers.context_compressor.tokens import (
    _extract_text,
    _is_archived,
    estimate_tokens,
)
from services.handlers.context_compressor.archive import (
    _identify_tool_turns,
    _WebSummary,
    _build_tc_name_map,
    archive_receipt,
    protected_content,
)


_LOOP_SUMMARY_PROMPT = (
    "你是工具调用记录压缩器。按以下格式输出（最多{max_chars}字）：\n\n"
    "【已查数据】列出关键数字（金额/数量/编码/状态），每条一行，数字必须精确\n"
    "【编码映射】模糊名→精确编码（如有）\n"
    "【失败操作】操作名+原因（如有）\n"
    "【进行中】未完成的查询意图（如有）\n\n"
    '某项无内容写"无"。数字禁止近似化。直接输出，不加前缀。'
)


def _build_loop_summary_input(
    messages: List[Dict[str, Any]],
    stale_indices: List[int],
) -> str:
    """将旧轮次消息格式化为摘要输入文本。"""
    lines: List[str] = []
    from services.handlers.chat.managed_receipts import KEY, declarations, controls
    from services.handlers.chat.content_tools import DISCOVER
    managed = declarations(messages)
    names = _build_tc_name_map(messages)
    for idx in stale_indices:
        msg = messages[idx]
        if (KEY in msg or controls.KEY in msg or msg.get('tool_call_id') in managed
                or names.get(msg.get('tool_call_id')) in (DISCOVER, 'file_search')):
            continue
        role = msg.get("role", "")
        content = _extract_text(msg.get("content", "") or "")
        if role == "assistant":
            # 提取工具调用名
            tool_names = [
                tc.get("function", {}).get("name", "?")
                for tc in msg.get("tool_calls", [])
            ]
            if tool_names:
                lines.append(f"AI 调用工具: {', '.join(tool_names)}")
            if content:
                text = content[:200] + "..." if len(content) > 200 else content
                lines.append(f"AI: {text}")
        elif role == "tool":
            text = content[:300] + "..." if len(content) > 300 else content
            lines.append(f"工具结果: {text}")
        elif role == "system":
            # 上下文提示（已识别编码等），简短保留
            if len(content) <= 200:
                lines.append(f"系统: {content}")
    return "\n".join(lines)


def _web_window(messages, candidates, end):
    """Only an adjacent run in this user turn may be folded into the live slot."""
    if any(m.get("role") == "user" for m in messages[end:]):
        return None
    start = end
    while start and start - 1 in candidates:
        start -= 1
    if start == end or messages[start].get("role") != "assistant":
        return None
    # Don't move a summary past a permission change, receipt, user or system message.
    previous = messages[start - 1] if start else None
    current = previous if isinstance(previous, _WebSummary) else None
    for i in reversed(range(start)):
        if messages[i].get("role") == "user":
            break
        if isinstance(messages[i], _WebSummary) and i != start - 1:
            return None
    else:
        return None  # a trusted boundary is required
    if current is not None and (len(current.segments) >= 8 or current != _WebSummary(current.segments)):
        return None
    return start, current


async def compact_loop_with_summary(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    trigger_ratio: float = 0.8,
    *, summary_scope=None, website=False,
) -> bool:
    """超阈值时调 LLM 将旧轮次消息压缩为摘要（原地修改）。

    触发条件：estimate_tokens > max_tokens * trigger_ratio
    失败降级：跳过摘要，靠 enforce_budget 兜底。

    Returns:
        是否执行了摘要压缩
    """
    current = estimate_tokens(messages)
    threshold = int(max_tokens * trigger_ratio)
    if current <= threshold:
        return False

    # 识别轮次，保留最近 2 轮
    turns = _identify_tool_turns(messages)
    if len(turns) <= 2:
        return False  # 轮次不够，没有可压缩的

    # 收集旧轮次的所有消息 index（assistant + tool + 中间 system）
    keep_turns = turns[-2:]
    # 找到保留区域的最小 index（assistant 在 tool[0] 前一条）
    first_keep_idx = min(
        turn_tools[0] - 1 for turn_tools in keep_turns
    )

    # Only compress complete, unprotected batches. Keep both sides of any
    # unresolved call and never turn a managed receipt into an ordinary summary.
    from services.handlers.chat.managed_receipts import declarations
    from services.handlers.chat.content_tools import DISCOVER, MEDIA_TOOLS
    managed = declarations(messages)
    candidates = set()
    for turn in turns[:-2]:
        start = turn[0] - 1
        calls = messages[start]["tool_calls"]
        ids = {c.get("id") for c in calls}
        if (not all(ids) or len(ids) != len(turn) or len(ids) != len(calls)
                or ids != {messages[i].get("tool_call_id") for i in turn}
                or ids.intersection(managed)
                or (website and (any(_is_archived(messages[i]) for i in (start, *turn))
                                 or any(c.get("function", {}).get("name") == "file_search" for c in calls)))
                or any(c.get("function", {}).get("name") in MEDIA_TOOLS | {DISCOVER} for c in calls)
                or any(protected_content(messages[i]) for i in (start, *turn))):
            continue
        candidates.update((start, *turn))
    if website:
        window = _web_window(messages, candidates, first_keep_idx)
        if not window:
            return False
        start, current_slot = window
        stale_indices = list(range(start, first_keep_idx))
        # A mostly protected prefix can leave only a tiny new result above
        # threshold. Don't pay or rewrite the slot every turn for that tail.
        if estimate_tokens(messages[start:first_keep_idx]) < max(1, threshold // 10):
            return False
    else:
        stale_indices = [i for i in range(first_keep_idx) if i in candidates or (
            messages[i].get("role") == "assistant" and not messages[i].get("tool_calls")
            and not protected_content(messages[i]))]

        if not stale_indices:
            return False

        # Keep one bounded listing in its original call batch. Sending signed
        # references to a summarizer would detach them from permission evidence.
        names = _build_tc_name_map(messages)
        for turn in reversed(turns[:-2]):
            if not any(names.get(messages[i].get("tool_call_id")) == "file_search" and (
                    "_file_listing_archive" in messages[i] or
                    _extract_text(messages[i].get("content") or "").startswith("[已归档] file_search "))
                    for i in turn):
                continue
            for i in turn:
                item = messages[i]
                if protected_content(item, names):
                    continue
                name = names.get(item.get("tool_call_id"), "")
                text = _extract_text(item.get("content") or "")
                if not text.startswith("[已归档") and (name == "file_search" or len(text) > 2000):
                    item["content"] = archive_receipt(item, text, name)
            batch = {turn[0] - 1, *turn}
            stale_indices = [i for i in stale_indices if i not in batch]
            break

    # 构建摘要输入
    summary_input = _build_loop_summary_input(messages, stale_indices)
    if not summary_input:
        return False

    # Phase 5: 优先使用增量记忆（如果有，零 LLM 调用）
    try:
        from services.handlers.session_memory import format_session_memory
        pre_built = format_session_memory()
    except Exception:
        pre_built = None

    try:
        from services.context_summarizer import first_summary
        from .summary_guard import guarded_summary

        max_chars = 500

        if pre_built:
            # 增量记忆可用，跳过 LLM 调用
            if website and len(pre_built) > max_chars:
                return False  # preserve the pending section; fall back to local archival
            summary = pre_built[:max_chars]
            logger.info(f"Loop summary: using pre-built session memory | len={len(summary)}")
        else:
            # 退化为 LLM 摘要
            loop_prompt = _LOOP_SUMMARY_PROMPT.format(max_chars=max_chars)
            summary = await guarded_summary(
                summary_scope, "loop",
                lambda: first_summary(summary_input, system_prompt_override=loop_prompt),
            )
            if not summary:
                logger.debug("Loop summary unavailable; keeping deterministic fallback")
                return False

        # 截断超长摘要
        if len(summary) > max_chars:
            if website:
                return False
            summary = summary[:max_chars]

    except Exception as e:
        logger.warning(f"Loop summary error, skipping | error={type(e).__name__}")
        return False

    if website:
        # Preserve the exact prefix and original position. Never rewrite an
        # earlier user turn, even if its text resembles our summary marker.
        if current_slot is None:
            messages[start:first_keep_idx] = [_WebSummary((summary,))]
        elif summary in current_slot.segments:
            # A duplicate memory snapshot is not proof it covers the new tool results.
            current_slot.stalled = True
            return False
        else:
            messages[start - 1:first_keep_idx] = [_WebSummary((*current_slot.segments, summary))]
        return True

    # 用摘要替换旧消息：删除 stale 消息，插入一条 system 摘要
    summary_msg = {
        "role": "system",
        "content": f"[工具循环摘要] {summary}",
    }

    # Keep deterministic historical outcomes in their original turn position;
    # an LLM summary may omit them while leaving the old user request intact.
    from services.handlers.chat_context.history_outcomes import archived_outcome_content
    removed = 0
    for idx in reversed(stale_indices):
        msg = messages[idx]
        outcome = archived_outcome_content(msg.get("content")) if msg.get("role") == "assistant" else None
        if outcome and not msg.get("tool_calls"):
            msg["content"] = outcome
            msg.pop("_dashscope_output", None)
            msg.pop("reasoning_content", None)
        else:
            messages.pop(idx)
            removed += 1

    # 找到第一条 assistant(tool_calls) 的位置，在其前面插入摘要
    insert_pos = 0
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            insert_pos = i
            break
    messages.insert(insert_pos, summary_msg)

    logger.info(
        f"Loop summary applied | removed={removed} msgs | "
        f"summary_len={len(summary)} | "
        f"tokens_before={current} | tokens_after={estimate_tokens(messages)}"
    )
    return True
