"""Token 估算 + 文本提取 + 归档判断 + System Prompt 去重。

所有依赖此模块的子模块（archive/budget/summary）共用的基础工具。
本模块不依赖任何其他 context_compressor 子模块。
"""

import json
from typing import Any, Dict, List


# 中英混合约 2.5 字符/token
_CHARS_PER_TOKEN = 2.5


def _extract_text(content: Any) -> str:
    """从 message content 提取纯文本（兼容 str 和 list[dict] 两种格式）。

    AgentResult.to_message_content() 返回 list[dict]，压缩器各环节
    需要统一用此函数提取文本，避免对 list 做字符串操作导致 TypeError。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return str(content) if content else ""


def estimate_tokens(messages: List[Dict[str, Any]]) -> int:
    """估算 messages 列表的总 token 数（基于字符数，偏保守）"""
    total_chars = 0
    for msg in messages:
        if msg.get("_history_facts"):
            total_chars += len(json.dumps(msg["_history_facts"], ensure_ascii=False))
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    total_chars += len(str(part.get("text", "")))
                    total_chars += len(str(part.get("url", "")))
        total_chars += len(msg.get("reasoning_content") or "")
        if msg.get("_dashscope_output"):
            total_chars += len(json.dumps(msg["_dashscope_output"], ensure_ascii=False))
        # tool_calls 参数也计入
        for tc in msg.get("tool_calls", []):
            func = tc.get("function", {})
            total_chars += len(func.get("arguments", ""))
    return int(total_chars / _CHARS_PER_TOKEN)


def _msg_tokens(msg: Dict[str, Any]) -> int:
    """单条消息的 token 估算"""
    return estimate_tokens([msg])


def _is_archived(msg: Dict[str, Any]) -> bool:
    """检查消息是否已被归档（兼容 str / list[dict] 两种 content 格式）"""
    text = _extract_text(msg.get("content", ""))
    return text.startswith("[已归档")


def deduplicate_system_prompts(messages: List[Dict[str, Any]]) -> None:
    """移除工具循环中累积的重复 system prompt（原地修改）

    只识别工具上下文组件拥有的消息，不按正文中出现的工具词语删规则。
    正常 prepare_tool_turn 已执行替换；此处兼容旧 checkpoint 和预算入口。
    """
    from services.handlers.tool_loop_context import is_tool_context_message
    ctx_indices = [i for i, msg in enumerate(messages) if is_tool_context_message(msg)]

    # 只保留最后一条，删除更早的
    if len(ctx_indices) > 1:
        for idx in reversed(ctx_indices[:-1]):
            messages.pop(idx)
