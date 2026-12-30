"""Conversation Actor 的副作用工具持久化幂等记录。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import sys
import json
from typing import Any, Protocol

from psycopg.types.json import Jsonb


class ToolInvocationStore(Protocol):
    def mark_stale(
        self,
        *,
        task_id: str,
        turn_id: str,
        tool_call_id: str,
        execution_token: str,
        stale_after_seconds: int = 900,
    ) -> dict[str, Any]:
        """将超时仍 running 的调用转为 uncertain。"""

    def begin(
        self,
        *,
        task_id: str,
        conversation_id: str,
        turn_id: str,
        execution_token: str,
        tool_call_id: str,
        tool_name: str,
        args_hash: str,
    ) -> dict[str, Any]:
        """登记工具调用并返回 execute/replay/uncertain 决策。"""

    def complete(
        self,
        *,
        task_id: str,
        turn_id: str,
        tool_call_id: str,
        execution_token: str,
        status: str,
        result: dict[str, Any],
        error_message: str = "",
    ) -> dict[str, Any]:
        """记录工具调用终态。"""


class DatabaseToolInvocationStore:
    """使用当前项目同步 PostgreSQL 客户端调用幂等 RPC。"""

    def __init__(self, db: Any) -> None:
        self._db = db
        self._reservation = None
        self._record_insert = False

    def for_task(self, state):
        """Bind all ledger RPCs to the same task scope without changing the shared store."""
        from services.task_execution.database_scope import task_database
        db = task_database(self._db, state)
        return self if db is self._db else DatabaseToolInvocationStore(db)

    @asynccontextmanager
    async def transaction(self, check):
        """Join begin, final checks and optional cache receipt on one scoped connection."""
        transaction = self._db.transaction()
        opening = asyncio.create_task(asyncio.to_thread(transaction.__enter__))
        try:
            db = await asyncio.shield(opening)
        except asyncio.CancelledError:
            await opening
            await asyncio.to_thread(transaction.__exit__, *sys.exc_info())
            raise
        scoped = DatabaseToolInvocationStore(db)
        scoped._record_insert = True
        try:
            yield scoped, db
            check()
        except BaseException:
            await asyncio.to_thread(transaction.__exit__, *sys.exc_info())
            raise
        else:
            # Once COMMIT is in flight, cancellation cannot roll it back. Only
            # withdraw a proven, still-owned, undispatched insert after success.
            commit = asyncio.create_task(asyncio.to_thread(transaction.__exit__, None, None, None))
            try:
                await asyncio.shield(commit)
                check()
            except (asyncio.CancelledError, Exception):
                # Re-await proves COMMIT succeeded before compensating for any
                # failed local guard. An unknown outcome propagates untouched.
                await commit
                if scoped._reservation is not None:
                    await asyncio.to_thread(self._withdraw, *scoped._reservation)
                raise

    def _withdraw(self, task_id, token, row_id):
        from core.db_scope import _scoped_cursor
        with _scoped_cursor(self._db.pool, self._db.scope) as cursor:
            cursor.execute("""
                WITH owner AS (
                    SELECT id FROM tasks WHERE id=%s AND execution_token=%s FOR UPDATE
                )
                DELETE FROM tool_invocations i USING owner
                WHERE i.task_id=owner.id AND i.id=%s AND i.execution_token=%s
                  AND i.status='running' AND i.completed_at IS NULL
            """, (task_id, token, row_id, token))

    def lookup(self, *, task_id, conversation_id, turn_id, tool_call_id):
        """Read an existing record after current access checks; never register IO."""
        response = (self._db.table("tool_invocations")
                    .select("tool_name,args_hash,status,result")
                    .eq("task_id", task_id).eq("conversation_id", conversation_id)
                    .eq("turn_id", turn_id).eq("tool_call_id", tool_call_id)
                    .maybe_single().execute())
        data = response.data if response else None
        if data is not None and not isinstance(data, dict):
            raise RuntimeError("ACTOR_TOOL_INVOCATION_LOOKUP_INVALID")
        return data

    def begin(
        self,
        *,
        task_id: str,
        conversation_id: str,
        turn_id: str,
        execution_token: str,
        tool_call_id: str,
        tool_name: str,
        args_hash: str,
    ) -> dict[str, Any]:
        response = self._db.rpc(
            "begin_tool_invocation",
            {
                "p_task_id": task_id,
                "p_conversation_id": conversation_id,
                "p_turn_id": turn_id,
                "p_execution_token": execution_token,
                "p_tool_call_id": tool_call_id,
                "p_tool_name": tool_name,
                "p_args_hash": args_hash,
            },
        ).execute()
        data = response.data if response else None
        if not isinstance(data, dict):
            raise RuntimeError("ACTOR_TOOL_INVOCATION_BEGIN_RESULT_INVALID")
        if self._record_insert and data.get("outcome") == "execute":
            row = (self._db.table("tool_invocations").select("id")
                   .eq("task_id", task_id).eq("turn_id", turn_id)
                   .eq("tool_call_id", tool_call_id.strip()).eq("execution_token", execution_token)
                   .eq("status", "running").single().execute())
            self._reservation = task_id, execution_token, row.data["id"]
        return data

    def mark_stale(
        self,
        *,
        task_id: str,
        turn_id: str,
        tool_call_id: str,
        execution_token: str,
        stale_after_seconds: int = 900,
    ) -> dict[str, Any]:
        response = self._db.rpc(
            "mark_stale_tool_invocation_uncertain",
            {
                "p_task_id": task_id,
                "p_turn_id": turn_id,
                "p_tool_call_id": tool_call_id,
                "p_execution_token": execution_token,
                "p_stale_after_seconds": stale_after_seconds,
            },
        ).execute()
        data = response.data if response else None
        if not isinstance(data, dict):
            raise RuntimeError("ACTOR_TOOL_INVOCATION_STALE_RESULT_INVALID")
        return data

    def complete(
        self,
        *,
        task_id: str,
        turn_id: str,
        tool_call_id: str,
        execution_token: str,
        status: str,
        result: dict[str, Any],
        error_message: str = "",
    ) -> dict[str, Any]:
        response = self._db.rpc(
            "complete_tool_invocation",
            {
                "p_task_id": task_id,
                "p_turn_id": turn_id,
                "p_tool_call_id": tool_call_id,
                "p_execution_token": execution_token,
                "p_status": status,
                "p_result": Jsonb(result),
                "p_error_message": error_message,
            },
        ).execute()
        data = response.data if response else None
        if not isinstance(data, dict):
            raise RuntimeError("ACTOR_TOOL_INVOCATION_COMPLETE_RESULT_INVALID")
        return data


def hash_tool_arguments(arguments: dict[str, Any]) -> str:
    """生成稳定参数指纹；只保存 hash，不把原始参数写入幂等表。"""
    encoded = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def serialize_tool_result(result: Any) -> dict[str, Any]:
    """保留可安全回放的最小结果，不复制整个大数据结果。"""
    from services.agent.agent_result import AgentResult
    from services.tools.result import ToolResult

    if isinstance(result, ToolResult):
        from core.config import get_settings
        from services.tools.result_payload import encode_result, decode_raw, legacy_agent_requires_record
        payload = encode_result(result)
        if (get_settings().tool_result_payload_write_version == 1
                or result.decision.replay_requirement == "record_required"
                or (result.kind == "agent" and legacy_agent_requires_record(result.raw, result.business_facts()))):
            # Remote identity and unresolved operations require lossless replay
            # even when ordinary writes are configured to use only the old shell.
            return payload
        # Apply the same safety boundary in the reader-first release, while
        # retaining the legacy outer format and projections for rollback readers.
        if result.kind == "agent":
            return {k: v for k, v in payload.items() if k != "tool_result"}
        result = (result.legacy_persistence_value() if result.exception is not None
                  else decode_raw(payload["tool_result"]))

    from schemas.multimodal import FileReadResult
    from services.scheduler.chat_task_manager import FormBlockResult
    from services.tools.result_payload import (
        _JSONBoundary, _agent_value, _record, decode_raw, validate_payload,
    )
    if isinstance(result, AgentResult):
        # The raw compatibility API has the same safety rules: no runtime handles
        # may leak through AgentResult.to_tool_content or default=str.
        safe = decode_raw({"kind": "agent", "raw": _agent_value(result, _JSONBoundary())})
        from services.tools.business_facts import agent_facts
        from services.tools.result_payload import legacy_agent_shell
        return validate_payload(legacy_agent_shell(safe, agent_facts(safe)))
    if isinstance(result, (str, int, float, bool)) or result is None:
        return validate_payload({"kind": "scalar", "value": result})
    if isinstance(result, (FileReadResult, FormBlockResult)):
        # Preserve the old string projection only for these known value objects,
        # after checking every field. Never stringify an arbitrary DB/lock/error.
        _JSONBoundary().copy(_record(result))
        return validate_payload({"kind": "scalar", "value": str(result)})
    return validate_payload({"kind": "json", "value": result})


def deserialize_tool_result(payload: Any) -> Any:
    """将幂等表的回放载荷恢复为工具循环可接受的结果。"""
    from services.agent.agent_result import AgentResult

    from services.tools.result_payload import extension_of, decode_raw
    extension = extension_of(payload)
    if extension is not None:
        # Full execution/audit restoration requires the currently authorized call.
        # Actor uses restore_result; the legacy API continues to return raw values.
        if extension["kind"] == "exception":
            return AgentResult(summary=extension["error"]["message"], status="error",
                               error_message=extension["error"]["kind"])
        return decode_raw(extension)
    if not isinstance(payload, dict):
        return str(payload)
    kind = payload.get("kind")
    # The rollback writer wrapped its error shell as a JSON value. Older
    # summaries were raw diagnostics and carried no evidence about dispatch.
    shell = payload.get("value") if kind == "json" else payload
    if isinstance(shell, dict) and shell.get("kind") == "error" and "summary" in shell:
        from services.tools.feedback import FEEDBACK, feedback
        code = shell.get("public_error_code")
        stage = shell.get("execution")
        if not isinstance(code, str) or code not in FEEDBACK or stage not in ("not_started", "failed", "uncertain"):
            code, stage = "TOOL_OUTCOME_UNKNOWN", "uncertain"
        return AgentResult(summary=feedback(code, stage), status="error", error_message=code,
                           metadata={"submission_state": stage, "public_error_code": code, "retryable": False})
    if kind == "agent_result":
        return AgentResult(
            summary=str(payload.get("summary") or ""),
            status=str(payload.get("status") or "unknown"),
            error_message=str(payload.get("error_message") or ""),
            emit_payloads=(
                payload.get("emit_payloads")
                if isinstance(payload.get("emit_payloads"), list)
                else []
            ),
        )
    if kind in {"scalar", "json"}:
        return payload.get("value")
    return str(payload)
