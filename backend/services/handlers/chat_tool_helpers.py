"""Chat 工具调用的纯参数与流增量辅助函数。"""

from __future__ import annotations

from typing import Any, Dict, List



def partition_tool_calls(
    tool_calls: List[Dict[str, Any]],
) -> List[tuple]:
    """按并发安全性把连续只读调用合并、写调用独立分批。"""
    from config.chat_tools import is_concurrency_safe

    batches: List[tuple] = []
    current_batch: List[Dict[str, Any]] = []
    current_safe = True
    for tool_call in tool_calls:
        safe = is_concurrency_safe(tool_call["name"])
        if safe and current_safe and current_batch:
            current_batch.append(tool_call)
        elif safe and not current_batch:
            current_safe = True
            current_batch = [tool_call]
        else:
            if current_batch:
                batches.append((current_safe, current_batch))
            current_batch = [tool_call]
            current_safe = safe
    if current_batch:
        batches.append((current_safe, current_batch))
    return batches


def accumulate_tool_call_delta(
    acc: Dict[int, Dict[str, Any]],
    deltas: list,
) -> None:
    """将流式 tool_call 增量累积到索引字典。"""
    for delta in deltas:
        entry = acc.setdefault(
            delta.index,
            {"id": "", "name": "", "arguments": ""},
        )
        if delta.id:
            entry["id"] = delta.id
        if delta.name:
            entry["name"] = delta.name
        if delta.arguments_delta:
            entry["arguments"] += delta.arguments_delta
