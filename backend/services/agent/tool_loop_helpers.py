"""ToolLoopExecutor 辅助函数

从 tool_loop_executor.py 拆出（V2.2 §三 500 行红线），承担：
- inject_tool：动态扩展隐藏工具到当前可见集
- invoke_tool_with_cache：缓存命中检查 + 工具执行 + 超时控制 + 状态分类

均为纯函数，无类状态依赖，可独立单测。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, FrozenSet, List, Tuple

from loguru import logger

from services.agent.agent_result import AgentResult


def inject_tool(
    tool_name: str,
    selected_tools: List[Dict[str, Any]],
    all_tools: List[Dict[str, Any]],
    exit_signals: FrozenSet[str],
    org_id: str,
    *, context=None,
) -> None:
    """模型调了隐藏的远程工具 → 从全量列表动态注入到 selected_tools（去重）

    副作用：mutate selected_tools。
    """
    if tool_name in exit_signals:
        return
    from services.tools import build_legacy_catalog, ToolPolicy, LegacyAdvertisement
    from services.tools.runtime_context import catalog_context
    registry = build_legacy_catalog()
    context = context or catalog_context(org_id)
    names = {t["function"]["name"] for t in selected_tools}
    selected_tools[:] = registry.resolve(
        context, policy=ToolPolicy(registry), advertisement=LegacyAdvertisement(names, registry=registry),
        discovered_names=(tool_name,),
    ).advertised_schemas()


async def invoke_tool_result_with_cache(
    executor: Any, cache: Any, tool_name: str, args: Dict[str, Any],
    budget: Any, default_timeout: float, *, call_id: str | None = None,
):
    """The live loop consumes the envelope, including failures and cache provenance."""
    from dataclasses import replace
    from uuid import uuid4
    from services.tools import ToolCall, ToolResult

    started = time.monotonic()
    tool_timeout = budget.tool_timeout(default_timeout) if budget else default_timeout
    runtime = executor.tool_runtime
    call = ToolCall(call_id or str(uuid4()), tool_name, args)
    try:
        result = await asyncio.wait_for(
            runtime.execute(tool_name, args, call_id=call.call_id, cache=cache),
            timeout=tool_timeout,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        from services.conversation_state import ConversationPauseRequested
        if isinstance(error, ConversationPauseRequested):
            raise
        context = runtime.context(call.call_id)
        decision = runtime.policy.decide(tool_name, context, args)
        cancelled = getattr(error.__cause__, "tool_result", None)
        result = ToolResult.from_exception(
            error, call=call, context=context, decision=cancelled.decision if cancelled else decision,
            handler_started=cancelled.execution.handler_started if cancelled else False,
        )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    result = replace(result, execution=replace(result.execution, elapsed_ms=elapsed_ms),
                     audit={**result.audit, "elapsed_ms": elapsed_ms})
    status = ("timeout" if result.status == "timeout" else "error") if result.is_failure else "success"
    return result, status, result.execution.cached, elapsed_ms


def _legacy_loop_error(result):
    return AgentResult(
        summary=result.public_failure(model=True), status="timeout" if result.status == "timeout" else "error",
        error_message=result.error.kind, metadata={"retryable": False},
    )


async def invoke_tool_with_cache(
    executor: Any, cache: Any, tool_name: str, args: Dict[str, Any],
    budget: Any, default_timeout: float, *, call_id: str | None = None,
) -> Tuple[Any, str, bool, int]:
    """Legacy helper API; production ToolLoop uses invoke_tool_result_with_cache."""
    result, status, cached, ms = await invoke_tool_result_with_cache(
        executor, cache, tool_name, args, budget, default_timeout, call_id=call_id,
    )
    if result.exception is not None:
        return _legacy_loop_error(result), status, cached, ms
    return result.to_legacy(), status, cached, ms


def outcome_facts(result):
    """A legacy string or lost envelope cannot attest execution or coverage."""
    from services.tools.result import ToolResult
    if isinstance(result, (ToolResult, AgentResult)):
        return result.business_facts()
    return dict(dispatch='unknown', business_status='unknown', coverage='unknown')


def builtin_outcome(event, attempt, hosted):
    """Provider activity is not a local invocation or proof of complete coverage."""
    from services.adapters.dashscope.responses import public_sources

    status = event['status']
    sources = []
    if status == 'completed' and event['name'] in hosted:
        sources = public_sources({'action': {'sources': event.get('sources')}})
    links = {source['url']: source['title'] or source['url'] for source in sources}
    business = 'error' if status == 'failed' else 'success' if sources else 'unknown'
    return dict(origin='builtin', attempt_id=getattr(attempt, 'attempt_id', None),
                tool_name=event['name'], tool_call_id=event['id'], status=status,
                dispatch='hosted', business_status=business, coverage='unknown',
                sources=list(links)), links
