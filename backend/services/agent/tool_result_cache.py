"""工具结果会话级 TTL 缓存

从 tool_loop_executor.py 拆出（V2.2 §三 500 行红线），
被 ToolLoopExecutor 内部持有，承载读工具的会话级缓存。

设计：
- 缓存资格由 ToolSpec.cacheable 单独声明，有状态的内核执行不跨调用复用
- 单条结果 > 8000 字符不缓存（防止内存膨胀）
- 缓存条目上限 50 条（满了跳过新增，简单策略）
- TTL 5 分钟，过期条目读取时主动删除
"""

import hashlib
import json
import time
from uuid import uuid4
from typing import Any, Dict, Optional, Tuple


def reusable_result(result: Any) -> bool:
    """普通跨调用复用只接受原始、完整的读取或分析结果。"""
    from services.agent.agent_result import AgentResult
    from services.tools.result import ToolResult

    if isinstance(result, str):
        return True
    if not isinstance(result, (AgentResult, ToolResult)) or result.status not in ("success", "empty"):
        return False
    facts = result.business_facts()
    if (facts.get("truncated") or facts["coverage"] == "partial"
            or (isinstance(getattr(result, "raw", result), AgentResult)
                and facts["business_status"] not in ("success", "empty"))):
        return False
    if isinstance(result, ToolResult):
        if result.kind == "form":
            return False
        execution = result.execution
        return (
            result.decision.operation in ("read", "analysis")
            and execution.status == "succeeded" and execution.handler_started
            and not (execution.cancelled or execution.cached or execution.replayed)
            and result.exception is None and result.error is None
            # AgentResult 可变，快照只应保存与封装时状态一致的业务结果。
            and (not isinstance(result.raw, AgentResult) or result.raw.status == result.status)
        )
    return True


class ToolResultCache:
    """会话级工具结果缓存（每个 ToolLoopExecutor 实例独立持有）"""

    _CACHE_TTL = 300.0  # 5 分钟
    _CACHE_MAX_ENTRIES = 50  # 最多缓存 50 条
    _CACHE_MAX_VALUE_CHARS = 8000  # 单条结果上限

    def __init__(self) -> None:
        self._store: Dict[str, Tuple[Any, float]] = {}
        self._source_ids: dict[str, tuple[Any, str]] = {}

    def source_id(self, tool_name: str, args: Dict[str, Any]) -> str | None:
        """Stable provenance for one legacy entry; get() keeps its old API."""
        key = self._key(tool_name, args)
        entry = self._store.get(key)
        if entry is None or time.monotonic() - entry[1] >= self._CACHE_TTL:
            self._source_ids.pop(key, None)
            return None
        existing = self._source_ids.get(key)
        if existing is None or existing[0] is not entry:
            existing = (entry, uuid4().hex)
            self._source_ids[key] = existing
        return existing[1]

    def _store_value(self, key: str, value: Any) -> None:
        self._source_ids.pop(key, None)
        self._store[key] = (value, time.monotonic())

    @staticmethod
    def is_cacheable(tool_name: str) -> bool:
        """Compatibility query of Spec cache eligibility; concurrency is independent."""
        from services.tools.catalog import definition_registry
        spec = definition_registry().get(tool_name)
        return spec.cacheable if spec else False

    @staticmethod
    def _key(tool_name: str, args: Dict[str, Any]) -> str:
        sorted_args = json.dumps(args, sort_keys=True, ensure_ascii=False)
        return f"{tool_name}:{hashlib.md5(sorted_args.encode()).hexdigest()}"

    def get(self, tool_name: str, args: Dict[str, Any]) -> Optional[Any]:
        if not self.is_cacheable(tool_name):
            return None
        key = self._key(tool_name, args)
        entry = self._store.get(key)
        if entry is None:
            return None
        if (time.monotonic() - entry[1]) < self._CACHE_TTL:
            # 兼容入口保留对象身份，写入后其业务状态仍可能变化。
            from services.agent.agent_result import AgentResult
            value = entry[0]
            if isinstance(value, AgentResult) and not reusable_result(value):
                return None
            return value
        # 过期条目删除，释放空间
        del self._store[key]
        self._source_ids.pop(key, None)
        return None

    def put(self, tool_name: str, args: Dict[str, Any], result: Any) -> None:
        if not self.is_cacheable(tool_name) or not reusable_result(result):
            return
        if len(self._store) >= self._CACHE_MAX_ENTRIES:
            return
        from services.tools.result import ToolResult
        from services.tools.result_payload import _JSONBoundary, _agent_value, encode_result

        if isinstance(result, str):
            size = len(result)
        else:
            if isinstance(result, ToolResult):
                result = value = encode_result(result)
            else:
                # 兼容直接调用方按完整安全载荷衡量，保留原对象返回 API。
                value = _agent_value(result, _JSONBoundary())
            size = len(json.dumps(value, ensure_ascii=False))
        if size <= self._CACHE_MAX_VALUE_CHARS:
            self._store_value(self._key(tool_name, args), result)
