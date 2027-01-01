"""层4: 旧轮次工具结果归档（零 API 调用）

包含两种归档策略：
- compact_stale_tool_results: 按 assistant+tool_calls 算轮次（企微链路用）
- compact_stale_by_user_turns:  按 user 消息算轮次 + 容量触发（Web 链路用）

设计文档：docs/document/TECH_Web端上下文压缩改造.md
"""

import re
from typing import Any, Dict, List, Tuple

from loguru import logger

from services.handlers.context_compressor.tokens import (
    _extract_text,
    estimate_tokens,
)


# staging 路径正则:同时兼容新协议(staging/xxx.parquet)和历史消息(STAGING_DIR + '/x')
# 新协议是主路径,历史正则保留用于解析归档前的旧 messages
# 新协议格式可能是:bare `staging/x.txt`(envelope 写)或 quoted `"staging/x.txt"`
_STAGING_PATH_RE = re.compile(
    r"(?:STAGING_DIR\s*\+\s*['\"]/?([^'\"]+)['\"]|staging/([^\s'\"]+))"
)


# ============================================================
# 轮次识别
# ============================================================


def _identify_tool_turns(
    messages: List[Dict[str, Any]],
) -> List[List[int]]:
    """识别工具循环的轮次边界，返回每轮的 tool 消息 index 列表。

    轮次边界 = role=assistant 且有 tool_calls 的消息。
    紧跟其后的连续 role=tool 消息属于同一轮。
    """
    turns: List[List[int]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            # 找到一轮的起点，收集后续 tool 消息
            tool_indices: List[int] = []
            j = i + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                tool_indices.append(j)
                j += 1
            if tool_indices:
                turns.append(tool_indices)
            i = j
        else:
            i += 1
    return turns


def _identify_user_turns(
    messages: List[Dict[str, Any]],
) -> List[Tuple[int, int]]:
    """按 role=user 切分用户对话回合（Web 端压缩用）。

    与 _identify_tool_turns 区别：
    - _identify_tool_turns：每个 assistant+tool_calls 算一轮（工具调用粒度）
    - _identify_user_turns：每个 user 消息开始一轮（用户对话粒度）

    Returns:
        List[(start_idx, end_idx)]：每一项是 [起点, 终点) 半开区间
        起点 = role=user 的消息 index
        终点 = 下一条 user 的 index（或 len(messages)）
        没有 user 消息时返回空列表。
    """
    user_indices: List[int] = [
        i for i, msg in enumerate(messages)
        if msg.get("role") == "user"
    ]
    if not user_indices:
        return []

    turns: List[Tuple[int, int]] = []
    for i, start in enumerate(user_indices):
        end = user_indices[i + 1] if i + 1 < len(user_indices) else len(messages)
        turns.append((start, end))
    return turns


def _build_tc_name_map(messages: List[Dict[str, Any]]) -> Dict[str, str]:
    """从 messages 中构建 tool_call_id → tool_name 映射。

    层4（compact_stale_tool_results）和层6（enforce_tool_budget）共用。
    """
    tc_map: Dict[str, str] = {}
    for msg in messages:
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls", []):
                tc_id = tc.get("id", "")
                name = tc.get("function", {}).get("name", "")
                if tc_id and name:
                    tc_map[tc_id] = name
    return tc_map


# ============================================================
# 归档压缩
# ============================================================


def protected_content(msg, names=None):
    """Permission-bound evidence and media cannot be represented by a text digest."""
    from services.handlers.chat.managed_receipts import KEY, controls
    from services.handlers.chat.content_tools import MEDIA_TOOLS
    if names and names.get(msg.get("tool_call_id")) in MEDIA_TOOLS:
        return True
    content = msg.get("content")
    return (msg.get("_retain_receipt") or KEY in msg or controls.KEY in msg
            or isinstance(content, list) and any(
                not isinstance(part, dict) or part.get("type") != "text" for part in content))


class _WebSummary(dict):
    """Ownership is local to live messages. JSON only contains role and content."""
    __slots__ = ("segments", "stalled")

    def __init__(self, segments):
        self.segments = segments
        self.stalled = False
        super().__init__(role="system", content="[工具循环摘要] " + "\n".join(segments))


def archive_long_tool_run(messages, max_tokens, trigger):
    """A single user turn can contain hundreds of tool rounds."""
    stalled = False
    for message in reversed(messages):
        if message.get("role") == "user":
            break
        if isinstance(message, _WebSummary):
            stalled = message.stalled
            break
    # A duplicate snapshot leaves more evidence in the prompt. Batch sooner
    # (60% instead of 70% by default), retaining both most recent complete rounds.
    high = min(trigger, 0.60) if stalled else trigger
    if estimate_tokens(messages) > int(max_tokens * high):
        target = 0 if stalled else int(max_tokens * 0.30)
        compact_stale_tool_results(messages, keep_turns=2, target_tokens=target)


def compact_stale_tool_results(
    messages: List[Dict[str, Any]],
    keep_turns: int = 2,
    *, target_tokens=None,
) -> int:
    """将旧轮次的 tool 结果智能归档（原地修改）。

    短结果（≤2000 字符）：不压缩（数字/时间/汇总都是关键信息）。
    大结果（>2000 字符）：保留元数据（staging 路径、字段名、记录数），压缩数据行。

    Args:
        messages: 消息列表
        keep_turns: 保留最近 N 轮的工具结果原文（安全网兜底）

    Returns:
        被压缩的 tool 消息条数
    """
    turns = _identify_tool_turns(messages)
    if len(turns) <= keep_turns:
        return 0

    tc_id_to_name = _build_tc_name_map(messages)

    remaining = estimate_tokens(messages) if target_tokens is not None else None
    stale_turns = turns[:-keep_turns]
    compacted = 0
    for tool_indices in stale_turns:
        if remaining is not None and remaining <= target_tokens:
            break
        for idx in tool_indices:
            msg = messages[idx]
            if protected_content(msg, tc_id_to_name):
                continue
            old_content = msg.get("content", "")
            old_text = _extract_text(old_content)
            if old_text.startswith("[已归档"):
                continue  # 已经压缩过

            # 短结果不压缩：压缩收益低，但可能丢失关键汇总数字/时间范围
            if len(old_text) <= 2000:
                continue

            # 大结果：保留元数据，压缩数据行
            tool_name = tc_id_to_name.get(msg.get("tool_call_id", ""), "")
            before = estimate_tokens([msg]) if remaining is not None else 0
            msg["content"] = archive_receipt(msg, old_text, tool_name)
            if remaining is not None:
                remaining -= before - estimate_tokens([msg])
            compacted += 1

    if compacted:
        logger.info(
            f"Stale tool results compacted | "
            f"total_turns={len(turns)} | compacted={compacted}"
        )
    return compacted


def compact_stale_by_user_turns(
    messages: List[Dict[str, Any]],
    keep_user_turns: int = 10,
    capacity_trigger: float = 0.7,
    max_tokens: int = 200000,
) -> int:
    """Web 端工具结果归档：按用户对话回合 + 容量触发（原地修改）。

    与 compact_stale_tool_results 的差异：
    1. 轮次按 user 消息切分（不是 assistant+tool_calls）
    2. 容量未到 capacity_trigger 时直接 return 0（不动 messages）
    3. 复用现有 _extract_archive_meta 压缩逻辑，输出格式与企微一致

    Args:
        messages: 消息列表
        keep_user_turns: 保留最近 N 次用户对话回合的工具结果原文
        capacity_trigger: 上下文使用率触发阈值（0~1），低于此值不压缩
        max_tokens: 真实模型容量基数（用于阈值计算）

    Returns:
        被压缩的 tool 消息条数（容量未到或轮次不足时为 0）
    """
    # 1. 容量检查：未到阈值直接放行
    current = estimate_tokens(messages)
    threshold = int(max_tokens * capacity_trigger)
    if current < threshold:
        return 0

    # 2. 按用户对话切分
    user_turns = _identify_user_turns(messages)
    if len(user_turns) <= keep_user_turns:
        return 0

    # 3. 收集旧轮次的所有 tool 消息 index
    stale_turns = user_turns[:-keep_user_turns]
    tc_id_to_name = _build_tc_name_map(messages)

    compacted = 0
    for start, end in stale_turns:
        for idx in range(start, end):
            msg = messages[idx]
            if msg.get("role") != "tool" or protected_content(msg, tc_id_to_name):
                continue

            old_content = msg.get("content", "")
            old_text = _extract_text(old_content)
            if old_text.startswith("[已归档"):
                continue  # 已经压缩过
            if len(old_text) <= 2000:
                continue  # 短结果不压缩

            # 大结果：保留元数据，压缩数据行
            tool_name = tc_id_to_name.get(msg.get("tool_call_id", ""), "")
            msg["content"] = archive_receipt(msg, old_text, tool_name)
            compacted += 1

    if compacted:
        logger.info(
            f"Web stale tool results compacted | "
            f"user_turns={len(user_turns)} | compacted={compacted} | "
            f"tokens_before={current} | tokens_after={estimate_tokens(messages)} | "
            f"threshold={threshold}"
        )
    return compacted


def archive_receipt(message, content, tool_name):
    index = message.pop("_file_listing_archive", None)
    if tool_name == "file_search":
        if isinstance(index, str) and index.startswith("[已归档] file_search "):
            return index
        return "[已归档] file_search 原列表缺少可核实的版本引用，请用户重新选择文件。"
    return _extract_archive_meta(_extract_text(content), tool_name)


def _extract_archive_meta(content: str, tool_name: str = "") -> str:
    """从大结果中提取元数据，生成归档文本。

    容错设计：提取失败时降级为"前 200 字符摘要"，不会 crash。
    """

    # 尝试从 <persisted-output> 提取 staging 信息
    staged_path = None
    original_size = len(content)
    fields_line = ""

    try:
        # 提取 staging 文件路径(两种格式:旧 STAGING_DIR 变量 / 新 staging/x 相对路径)
        path_match = _STAGING_PATH_RE.search(content)
        if path_match:
            staged_path = path_match.group(1) or path_match.group(2)

        # 提取原始大小
        size_match = re.search(r'Output too large \((\d+) chars\)', content)
        if size_match:
            original_size = int(size_match.group(1))

        # 从文件名提取工具名（兜底）
        if not tool_name and staged_path:
            name_match = re.match(r'tool_result_(.+?)_[a-f0-9]+\.txt', staged_path)
            if name_match:
                tool_name = name_match.group(1)

        # 提取字段名（preview 首行通常是列标题）
        preview_match = re.search(r'Preview.*?:\n(.+)', content)
        if preview_match:
            first_line = preview_match.group(1).strip()
            # 检测是否是列标题行（含 | 分隔符或 tab）
            if '|' in first_line or '\t' in first_line:
                cols = [c.strip() for c in re.split(r'[|\t]', first_line) if c.strip()]
                if cols:
                    fields_line = f"字段: {', '.join(cols[:8])}"

        # 提取记录数
        count_match = re.search(r'共\s*(\d[\d,]*)\s*(?:条|行|件|项|笔)', content)
        if count_match and fields_line:
            fields_line += f" | 共 {count_match.group(1)} 条记录"
        elif count_match:
            fields_line = f"共 {count_match.group(1)} 条记录"

    except Exception as e:
        logger.debug(f"Archive meta extraction failed | error={e}")
        # 最终降级：极少触发（>2000字符且无 <persisted-output> 的场景几乎不存在）
        label = tool_name or "工具"
        return f"[已归档] {label} 结果（原始 {len(content)} 字符）\n{content[:200]}..."

    # 组装归档文本
    label = tool_name or "工具"
    lines = [f"[已归档] {label} 查询结果（原始 {original_size} 字符）"]
    if staged_path:
        lines.append(f"数据文件: staging/{staged_path}")
    if fields_line:
        lines.append(fields_line)

    # 如果什么元数据都没提取到
    if not staged_path and not fields_line:
        # 最终降级：极少触发（>2000字符且无 <persisted-output> 的场景几乎不存在）
        lines.append(content[:200] + "...")

    return "\n".join(lines)
