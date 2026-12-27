"""Agent 三态停止策略

三态停止模型：continue → wrap_up → hard_fail
运行时硬控制，不依赖模型自觉。

设计文档：docs/document/TECH_Agent停止策略产品化.md

核心组件：
- ResultClass：工具结果分类（SUCCESS/RETRYABLE/NEEDS_INPUT/AMBIGUOUS/FATAL）
- StopDecision：运行时决策（CONTINUE/WRAP_UP/HARD_FAIL）
- FailureTracker：连续失败追踪器
- StopPolicyConfig：可配置阈值（不同 Agent 可调）
- classify_tool_result()：结构化信号优先 + 关键词 fallback
- evaluate()：运行时主决策函数
- synthesize_wrap_up()：Final Synthesis Turn（不传 tools，强制纯文本）
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from itertools import groupby
from typing import Any, Callable, Optional

from loguru import logger


# ============================================================
# 结果分类
# ============================================================

class ResultClass(str, Enum):
    """工具执行结果的语义分类

    severity 由枚举值的 _SEVERITY 排序定义，数值越大越严重。
    """
    SUCCESS = "success"
    RETRYABLE = "retryable"       # 超时、瞬时网络错误
    NEEDS_INPUT = "needs_input"   # 缺参数、缺确认
    AMBIGUOUS = "ambiguous"       # 多候选、多种合理解释
    FATAL = "fatal"               # 权限不足、工具不存在、schema 错误


# 严重度排序（数值越大越严重），用于多工具并行时取最严重结果
_SEVERITY: dict[ResultClass, int] = {
    ResultClass.SUCCESS: 0,
    ResultClass.RETRYABLE: 1,
    ResultClass.AMBIGUOUS: 2,
    ResultClass.NEEDS_INPUT: 3,
    ResultClass.FATAL: 4,
}


def most_severe(classes: list[ResultClass]) -> ResultClass:
    """从多个 ResultClass 中取最严重的（多工具并行场景）"""
    if not classes:
        return ResultClass.SUCCESS
    return max(classes, key=lambda c: _SEVERITY.get(c, 0))


class StopDecision(str, Enum):
    """运行时停止决策"""
    CONTINUE = "continue"
    WRAP_UP = "wrap_up"
    HARD_FAIL = "hard_fail"


# ============================================================
# 错误分类器
# ============================================================

NOT_SENT = frozenset({"not_dispatched", "not_started", "not_submitted", "not_accepted"})


def unresolved(facts, *, may_write, failed=False):
    """Only a possible effect needs original-order reconciliation, live or restored."""
    if not may_write or facts.get("submission_state") in NOT_SENT:
        return False
    if (facts.get("submission_state") in {
        "accepted", "submitted", "uncertain", "acceptance_unknown",
        "outcome_unknown", "confirmation_required", "partial",
    } or facts.get("business_status") == "waiting"):
        return True
    return (facts.get("dispatch") != "not_started"
            and (failed or facts.get("business_status") in {"error", "timeout", "unknown", "partial"}))


def requires_reconciliation(result):
    from services.tools.result import ToolResult

    if not isinstance(result, ToolResult):
        return False
    may_write = (result.decision.operation not in {"read", "analysis"}
                 or result.decision.risk_level != "safe")
    return unresolved(result.business_facts(), may_write=may_write, failed=result.is_failure)


def classify_tool_result(
    result: Any,
    audit_status: str,
) -> ResultClass:
    """分类工具执行结果。

    优先级：audit_status > AgentResult 结构化状态 > 关键词 fallback。
    """
    from services.tools.result import ToolResult
    if isinstance(result, ToolResult):
        if result.execution.cancelled or result.outcome == "uncertain" or requires_reconciliation(result):
            return ResultClass.FATAL
        # A persisted resource receipt identifies the failure, never a live
        # selection. Keep it out of both the success and text fallback paths.
        resource_receipt = result.error is not None and result.error.kind.startswith("RESOURCE_")
        if not result.is_failure and not resource_receipt:
            return ResultClass.SUCCESS
        if result.status in {"denied", "confirmation_required"}:
            return ResultClass.FATAL
        if result.error and result.error.retryable is False:
            return ResultClass.FATAL
        if result.error and result.error.category in {"task", "budget", "verification", "access", "uncertain", "duplicate"}:
            return ResultClass.FATAL
        from services.file_resources import FileTargetError
        from services.tools.resource_access import ResourceAccessError
        live_resource = isinstance(result.exception, (FileTargetError, ResourceAccessError))
        if resource_receipt or live_resource:
            if not (resource_receipt and live_resource and result.error.kind == result.exception.code):
                return ResultClass.FATAL
            recovery = result.exception.recovery
            hints = result.error.retry_context
            if (result.kind != "exception" or result.status != "error" or recovery == "stop"
                    or result.outcome != "not_started" or result.execution.handler_started or result.execution.attempts
                    or result.execution.cached or result.execution.replayed or "origin" in result.audit):
                return ResultClass.FATAL
            if (not isinstance(hints, dict) or hints.get("recovery_action") != recovery
                    or hints.get("effective_scope") != result.exception.scope):
                return ResultClass.FATAL
            # A new model choice still passes normal authorization and budgets.
            if recovery in {"select_scope", "search_again"} or (
                recovery == "select_resource" and isinstance(result.exception, FileTargetError)
                and result.exception.target is not None
            ):
                return ResultClass.RETRYABLE
            if result.error.kind == "RESOURCE_AMBIGUOUS":
                return ResultClass.AMBIGUOUS
            return ResultClass.RETRYABLE if recovery == "select_resource" else ResultClass.FATAL
        # Wording never determines control for a live envelope. Returned reads
        # and verified non-submissions can consume the existing correction budget.
        if (result.execution.status == "not_started"
                or result.business_facts().get("submission_state") in NOT_SENT
                or (result.decision.operation in {"read", "analysis"} and result.decision.risk_level == "safe")):
            return ResultClass.RETRYABLE
        return ResultClass.FATAL

    # ── 第一优先级：audit_status（旧调用方兼容） ──
    if audit_status == "success":
        return ResultClass.SUCCESS
    if audit_status == "timeout":
        return ResultClass.RETRYABLE

    # ── 第二优先级：AgentResult 结构化状态 ──
    from services.agent.agent_result import AgentResult
    if isinstance(result, AgentResult):
        if not result.is_failure:
            return ResultClass.SUCCESS
        # is_failure = True（error / timeout）
        if result.status == "timeout":
            return ResultClass.RETRYABLE
        # status == "error"：从 error_message 进一步细分
        return _classify_error_text(result.error_message)

    # ── 第三优先级：纯字符串结果（老工具 fallback） ──
    if isinstance(result, str) and audit_status == "error":
        return _classify_error_text(result)

    return ResultClass.RETRYABLE  # 未知错误默认可重试一次


# ── 关键词 fallback（仅处理纯字符串错误） ──

_FATAL_PATTERNS = (
    "权限", "permission", "forbidden", "401", "403",
    "not found", "不存在", "schema", "invalid",
)
_NEEDS_INPUT_PATTERNS = (
    "缺少", "missing", "未指定", "请提供", "请确认",
    "无法确定", "need", "require",
)
_AMBIGUOUS_PATTERNS = (
    "匹配到", "多个", "候选", "multiple", "ambiguous",
    "哪一个", "which",
)


def _classify_error_text(text: str) -> ResultClass:
    """关键词 fallback 分类（仅在无结构化信号时使用）"""
    if not text:
        return ResultClass.RETRYABLE
    sample = text[:200].lower()
    # 顺序：fatal > needs_input > ambiguous > retryable
    if any(p in sample for p in _FATAL_PATTERNS):
        return ResultClass.FATAL
    if any(p in sample for p in _NEEDS_INPUT_PATTERNS):
        return ResultClass.NEEDS_INPUT
    if any(p in sample for p in _AMBIGUOUS_PATTERNS):
        return ResultClass.AMBIGUOUS
    return ResultClass.RETRYABLE


# ============================================================
# 失败追踪器
# ============================================================

@dataclass
class FailureTracker:
    """连续失败追踪器（每次循环 run() 构造一份）"""
    consecutive_failures: int = 0
    same_error_streak: int = 0
    last_error_signature: str = ""
    total_failures: int = 0
    has_meaningful_progress: bool = False

    # Count by action across unrelated successes, including tool discovery.
    attempts: dict[str, int] = field(default_factory=dict)

    def record_attempt(self, key: str) -> None:
        self.attempts[key] = self.attempts.get(key, 0) + 1
        self.same_error_streak = self.attempts[key]

    def record_success(self) -> None:
        """工具成功 → 重置连续计数，标记有进展"""
        self.consecutive_failures = 0
        self.same_error_streak = 0
        self.last_error_signature = ""
        self.has_meaningful_progress = True

    def record_failure(self, tool_name: str, error_text: str) -> None:
        """工具失败 → 更新计数 + 错误签名"""
        self.consecutive_failures += 1
        self.total_failures += 1
        sig = self._make_signature(tool_name, error_text)
        if sig == self.last_error_signature:
            self.same_error_streak += 1
        else:
            self.same_error_streak = 1
            self.last_error_signature = sig

    @staticmethod
    def _make_signature(tool_name: str, error_text: str) -> str:
        """错误签名：工具名 + 错误前缀 hash（不含参数值，检测同类错误）"""
        prefix = error_text[:80] if error_text else ""
        return f"{tool_name}:{hashlib.md5(prefix.encode()).hexdigest()[:8]}"


# ============================================================
# 停止策略配置
# ============================================================

@dataclass(frozen=True)
class StopPolicyConfig:
    """停止策略配置 — 不同 Agent 可装配不同参数"""

    # ── 失败阈值 ──
    max_same_error_retries: int = 1       # 同类错误最多重试 N 次
    max_consecutive_for_wrap: int = 3     # 连续失败 N 次 → wrap_up

    # ── 收尾预算 ──
    wrap_up_turns_reserved: int = 1       # 预留给 wrap_up 合成的轮次


# ============================================================
# 运行时主决策
# ============================================================

def evaluate(
    tracker: FailureTracker,
    result_class: ResultClass,
    config: StopPolicyConfig,
    turns_remaining: int,
) -> StopDecision:
    """运行时主决策函数 — 每轮工具执行后调用，产出 StopDecision。

    调用方：ToolLoopExecutor.run() 主循环。
    不在 Hook 里调用。
    """
    # ── 成功 → 继续 ──
    if result_class == ResultClass.SUCCESS:
        return StopDecision.CONTINUE

    # ── 永久性错误 → 不重试 ──
    if result_class == ResultClass.FATAL:
        return StopDecision.WRAP_UP

    # ── 需要用户输入 / 歧义 → wrap_up ──
    if result_class in (ResultClass.NEEDS_INPUT, ResultClass.AMBIGUOUS):
        return StopDecision.WRAP_UP

    # ── 可重试错误 → 按连续次数升级 ──
    if tracker.same_error_streak > config.max_same_error_retries:
        return StopDecision.WRAP_UP   # 同类错误重试够了

    if tracker.consecutive_failures >= config.max_consecutive_for_wrap:
        return StopDecision.WRAP_UP   # 连续失败达上限，强制收尾

    if turns_remaining <= config.wrap_up_turns_reserved:
        return StopDecision.WRAP_UP   # 预算快没了，收尾

    return StopDecision.CONTINUE      # 允许重试一次


# ============================================================
# wrap_up 合成
# ============================================================

_WRAP_UP_SYSTEM_PROMPT = (
    "任务执行已停止。请基于以下信息，直接给用户一个总结性回答：\n"
    "1) 已确认的结果\n"
    "2) 未完成的部分及原因\n"
    "3) 建议用户接下来怎么做\n\n"
    "如果已有足够结果，直接给出完整回答即可。不要调用工具。"
)


_STEP_STATES = {
    "completed": "步骤完成", "success": "步骤完成", "error": "返回异常",
    "failed": "执行失败", "succeeded": "已返回",
    "accepted": "已受理", "partial": "部分完成", "confirmation_required": "待确认", "cancelled": "已取消",
    "waiting": "等待处理", "empty": "查询为空", "plan": "仅提供计划", "timeout": "执行超时",
    "not_started": "未启动", "uncertain": "结果未知", "unknown": "结果未知",
}


def _step_state(block: dict) -> str:
    state = block.get("execution_status")
    # succeeded 仅表示处理器返回，不能覆盖业务异常。
    if not state or state == "succeeded":
        state = (block.get("business_facts") or {}).get("business_status") or block.get("status") or state
    return state if isinstance(state, str) and state in _STEP_STATES else "unknown"


def fallback_progress(blocks: list[dict]) -> str:
    """无可用模型正文时只报告步骤状态，不推断业务成果或重发工具内容。"""
    from collections import Counter

    counts = Counter(_STEP_STATES[_step_state(b)] for b in blocks if b.get("type") == "tool_step")
    return "，".join(f"{label} {count} 项" for label, count in counts.items())


def build_synthesis_context(
    content_blocks: list[dict] | None = None,
    emit_payloads: list[dict] | None = None,
    *,
    metadata_only: bool = False,
) -> str:
    """默认返回已投影记录的展示摘要。系统消息只可使用枚举状态与计数。"""
    parts: list[str] = []
    steps = []
    for block in content_blocks or ():
        if block.get("type") != "tool_step":
            continue
        state = _step_state(block)
        if metadata_only:
            steps.append(state)
        else:
            preview = str(block.get("output", block.get("result", "")))[:200]
            steps.append(f"- {block.get('tool_name', 'unknown')}({state}): {preview}")
    if steps and metadata_only:
        steps = [f"- {state} × {sum(1 for _ in run)}" for state, run in groupby(steps)]
    if steps:
        parts.append("## 工具执行记录（按步骤顺序）\n" + "\n".join(steps))

    if emit_payloads:
        if metadata_only:
            parts.append(f"已生成的产物数量：{len(emit_payloads)}")
        else:
            items = []
            for p in emit_payloads:
                label = p.get("title") or p.get("name") or p.get("alt") or p.get("label") or ""
                items.append(f"- [{p.get('kind', '?')}] {label}")
            parts.append("## 已生成的产物\n" + "\n".join(items))
    return "\n\n".join(parts)


def _slim_messages_for_synthesis(
    messages: list[dict],
    keep_recent: int = 3,
    *,
    content_blocks: list[dict] | None = None,
) -> list[dict]:
    """在已执行上下文预算的消息上按用户轮次裁剪，保留原顺序及完整工具组。

    工具图片、补充要求也可能是 user。当前任务最早的回执将保留范围
    扩展到发起请求及其上轮，原消息上的资源来源供每次模型尝试重新投影。
    """
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(users) <= keep_recent:
        return list(messages)
    start = users[-keep_recent]
    current = {b["tool_call_id"] for b in content_blocks or ()
               if b.get("type") == "tool_step" and b.get("tool_call_id")}
    for index, msg in enumerate(messages[:start]):
        if msg.get("role") == "tool" and msg.get("tool_call_id") in current:
            preceding = [i for i in users if i < index]
            start = preceding[-2] if len(preceding) > 1 else 0
            break
    return [m for i, m in enumerate(messages) if i >= start or m.get("role") == "system"]


_WRAP_UP_TIMEOUT = 15.0  # wrap_up 合成超时（秒）


async def synthesize_wrap_up(
    model_gateway: Any = None,
    messages: list[dict] | None = None,
    content_blocks: list[dict] | None = None,
    emit_payloads: list[dict] | None = None,
    reason: str = "",
    timeout: float = _WRAP_UP_TIMEOUT,
    *,
    adapter: Any = None,
    skill_context: bool = False,
    on_usage: Callable[[Any], None] | None = None,
) -> str | None:
    """Final Synthesis Turn — 不传 tools,强制纯文本输出。

    返回合成文本,失败返回 None(调用方走 hard_fail 兜底)。
    超时默认 15 秒,避免 LLM 响应慢时无限阻塞。
    """
    import asyncio

    model_gateway = model_gateway or adapter
    if model_gateway is None or messages is None:
        raise ValueError("MODEL_GATEWAY_AND_MESSAGES_REQUIRED")

    # 构建补充上下文
    extra_ctx = build_synthesis_context(content_blocks, emit_payloads, metadata_only=True)
    system_content = _WRAP_UP_SYSTEM_PROMPT
    if extra_ctx:
        system_content += f"\n\n{extra_ctx}"
    if reason:
        system_content += f"\n\n停止原因：{reason}"

    # 精简 messages 降低 token 消耗
    slim = _slim_messages_for_synthesis(messages, content_blocks=content_blocks)
    from services.task_execution.control_hints import project_control_hints
    slim = project_control_hints(slim, [])
    slim.append({"role": "system", "content": system_content})

    async def _collect() -> str | None:
        text = ""
        async for chunk in model_gateway.stream_chat(
            messages=slim, tools=None, enable_builtin_tools=False, temperature=0.3,
            **({"skill_context": True} if skill_context else {}),
        ):
            if on_usage is not None:
                on_usage(chunk)
            if chunk.content:
                text += chunk.content
        return text.strip() if text and text.strip() else None

    try:
        # 关键：不传 tools → 模型无法调用工具，只能生成文本
        return await asyncio.wait_for(_collect(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(f"wrap_up synthesis timeout | timeout={timeout}s")
        return None
    except Exception as e:
        logger.warning(f"wrap_up synthesis failed | error={e}")
        return None
