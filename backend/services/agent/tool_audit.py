"""
工具调用结构化审计日志

每次工具执行后 fire-and-forget 写入 tool_audit_log 表，
失败只 warning 不阻塞主流程。

用途：
- 按 task_id 查完整调用链
- 按 tool_name 统计调用频次/耗时/错误率
- 按 org_id + 时间段查企业使用情况
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict

from loguru import logger


@dataclass
class ToolAuditEntry:
    """单次工具调用的审计记录"""
    task_id: str
    conversation_id: str
    user_id: str
    org_id: str
    tool_name: str
    tool_call_id: str
    turn: int
    args_hash: str          # MD5(sorted args JSON)
    result_length: int
    elapsed_ms: int
    status: str             # success / timeout / error
    is_cached: bool = False
    is_truncated: bool = False
    # v6: 可观测性扩展
    prompt_tokens: int = 0
    completion_tokens: int = 0
    trace_id: str = ""
    # Correlated structured log only; governed MCP facts use explicit columns.
    execution: dict[str, Any] = field(default_factory=dict)
    # Present only for a platform-reviewed MCP invocation; values are fixed
    # identifiers and a result digest, never arguments, results, or credentials.
    connector_id: str | None = None
    capability: str | None = None
    remote_tool_name: str | None = None
    invocation_status: str | None = None
    replay_requirement: str | None = None
    replayed: bool | None = None
    result_sha256: str | None = None
    error_code: str | None = None


def mcp_audit_columns(fields: dict[str, Any]) -> dict[str, Any]:
    """Project reviewed identifiers only. PostgreSQL rechecks the live source on insert."""
    facts = (
        fields.get("connector_id"), fields.get("capability"),
        fields.get("remote_tool_name"), fields.get("replay_requirement"),
    )
    if facts != ("test-readonly", "test.sample.read", "lookup_sample", "record_required"):
        if (not all(isinstance(v, str) for v in facts) or not re.fullmatch(_UUID, facts[0])
                or not re.fullmatch("[0-9a-f]{64}", facts[1])
                or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", facts[2])
                or facts[3] != "record_required"):
            return {}
    invocation_status = fields.get("invocation_status")
    replayed = fields.get("replayed")
    digest = fields.get("result_sha256")
    error_code = fields.get("error_code")
    safe_errors = {
        "MCP_TOOL_NOT_ALLOWLISTED", "MCP_REPLAY_UNVERIFIED", "MCP_INCOMPATIBLE", "MCP_PAYLOAD_LIMIT", "MCP_ARGUMENTS_INVALID",
        "MCP_AUTH_FAILED", "MCP_CONNECTOR_DISABLED", "MCP_CREDENTIAL_UNAVAILABLE",
        "MCP_FEATURE_DISABLED", "MCP_HEALTH_FAILED", "MCP_REMOTE_ERROR",
        "MCP_PROTOCOL_ERROR", "MCP_RESULT_INVALID", "MCP_SCHEMA_NOT_REVIEWED",
        "MCP_TIMEOUT", "MCP_TOOL_ERROR", "MCP_UNAVAILABLE", "MCP_CANCELLED",
    }
    if (invocation_status not in {"not_started", "succeeded", "failed", "uncertain"}
            or type(replayed) is not bool
            or (digest is not None and (
                not isinstance(digest, str) or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
            ))
            or (error_code is not None and error_code not in safe_errors)):
        return {}
    return {
        "connector_id": facts[0],
        "capability": facts[1],
        "remote_tool_name": facts[2],
        "replay_requirement": facts[3],
        "invocation_status": invocation_status,
        "replayed": replayed,
        "result_sha256": digest,
        "error_code": error_code,
    }


def build_args_hash(args: Dict[str, Any]) -> str:
    """生成参数摘要（MD5 hash，不存明文）"""
    sorted_json = json.dumps(args, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(sorted_json.encode()).hexdigest()[:12]


_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ACTOR_CALL = rf"actor-call:{_UUID}:round:[0-9]{{1,10}}:index:[0-9]{{1,10}}:[0-9a-f]{{24}}"


def _log_id(value: str) -> str:
    """Only expose canonical IDs. Client and provider IDs can contain arbitrary text."""
    if not isinstance(value, str) or not value:
        return ""
    if re.fullmatch(_UUID, value) or re.fullmatch(_ACTOR_CALL, value):
        return value
    return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def warn_audit_failure(stage: str, task_id: str, tool_call_id: str, error: Exception) -> None:
    """Use the same identity at dispatch and insert. DB errors may include full rows."""
    task, call = _log_id(task_id), _log_id(tool_call_id)
    logger.bind(task_id=task, tool_call_id=call, audit_stage=stage).warning(
        "Tool audit {} failed | task={} | call={} | error={}",
        stage, task, call, type(error).__name__,
    )


async def record_tool_audit(db: Any, entry: ToolAuditEntry) -> None:
    """写入审计记录（fire-and-forget，失败只 warning）

    调用方应通过 asyncio.create_task() 调用本函数，确保不阻塞工具返回。
    DB SDK 是同步调用，用 asyncio.to_thread 避免阻塞事件循环。
    """
    import asyncio

    try:
        row = asdict(entry)
        execution = row.pop("execution")
        if execution:
            call = _log_id(entry.tool_call_id)
            logger.bind(tool_execution=execution, tool_call_id=call,
                        task_id=_log_id(entry.task_id), trace_id=_log_id(entry.trace_id)).info(
                "Tool audit execution | tool={} | call={} | facts={}",
                entry.tool_name, call, json.dumps(execution, ensure_ascii=False),
            )
        if entry.connector_id not in (None, "test-readonly"):
            from services.tools.mcp_org import scoped_mcp_database
            db = scoped_mcp_database(db, org_id=entry.org_id, actor_user_id=entry.user_id)
        await asyncio.to_thread(
            lambda: db.table("tool_audit_log").insert(
                row, returning=False,
            ).execute()
        )
    except Exception as e:
        warn_audit_failure("write", entry.task_id, entry.tool_call_id, e)
