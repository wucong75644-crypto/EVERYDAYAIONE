"""消息生成 POST 的幂等执行权、指纹和响应重放。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from loguru import logger
from psycopg.errors import RaiseException

from core.exceptions import AppException
from schemas.message import (
    ConversationControlResponse,
    GenerateRequest,
    GenerateResponse,
    serialize_content_parts,
)


_RUNTIME_PARAM_KEYS = {
    "_selected_skill",
    "_skill_task_mode",
    "_media_skills",
    "_skill_intent",
    "_skill_retry",
    "_task_slot_id",
    "_prefetched_summary",
    "_org_id",
    "_user_location",
}


@dataclass(frozen=True)
class IdempotencyClaim:
    request_id: str
    replay_response: GenerateResponse | ConversationControlResponse | None = None


class MessageIdempotencyService:
    """在业务副作用前抢占请求，并保存可重放终态。"""

    def __init__(self, db: Any, user_id: str, org_id: str | None) -> None:
        self.db = db
        self.user_id = user_id
        self.org_id = org_id

    def receipt(
        self, conversation_id: str, key: str, client_task_id: str, assistant_message_id: str,
    ) -> dict[str, str]:
        """Read only the original admission facts. Absence never authorizes resending."""
        query = (
            self.db.table("message_generation_requests")
            .select("user_message_id, response_body->>'kind' AS kind, response_body->>'task_id' AS task_id")
            .eq("user_id", self.user_id)
            .eq("conversation_id", conversation_id)
            .eq("idempotency_key", key)
            .eq("client_task_id", client_task_id)
            .eq("assistant_message_id", assistant_message_id)
            .eq("status", "completed")
            .eq("response_status", 200)
            .gt("expires_at", datetime.now(timezone.utc).isoformat())
        )
        query = query.eq("org_id", self.org_id) if self.org_id else query.is_("org_id", "null")
        rows = query.execute().data
        if not rows or len(rows) != 1:
            return {"status": "unknown"}
        row = rows[0]
        if row.get("kind") == "control":
            # A control acts on an existing turn. Never fabricate a new message pair.
            return {"status": "accepted", "kind": "control"}
        result = {"status": "accepted", "assistant_message_id": assistant_message_id}
        if row.get("task_id"):
            result["task_id"] = row["task_id"]
        if row.get("user_message_id"):
            result["user_message_id"] = str(row["user_message_id"])
        return result

    def claim(
        self,
        request: Request,
        conversation_id: str,
        body: GenerateRequest,
    ) -> IdempotencyClaim | None:
        """抢占执行权；旧客户端未传幂等键时保持原行为。"""
        key = self._resolve_key(request, body)
        selection = getattr(body, "single_file_ref", None)
        if key is None:
            if selection is not None:
                raise AppException(code="SINGLE_FILE_REQUEST_KEY_REQUIRED", message="单文件分析需要请求标识", status_code=400)
            return None
        if not 1 <= len(key) <= 100:
            raise AppException(
                code="IDEMPOTENCY_KEY_INVALID",
                message="幂等标识长度必须在 1 到 100 个字符之间",
                status_code=400,
            )
        if not body.client_task_id or not body.assistant_message_id:
            raise AppException(
                code="IDEMPOTENCY_IDS_REQUIRED",
                message="幂等请求缺少客户端任务或消息 ID",
                status_code=400,
            )

        fingerprint = self.build_fingerprint(conversation_id, body)
        database, rpc, extra = self.db, "claim_message_generation_request", {}
        if selection is not None:
            from services.task_execution.user_control import scope_database
            database = scope_database(self.db, self.user_id, self.org_id)
            rpc = "claim_single_file_request_v1"
            extra = {"p_resource_id": selection}
        query = database.rpc(
            rpc,
            {
                **extra,
                "p_org_id": self.org_id,
                "p_user_id": self.user_id,
                "p_conversation_id": conversation_id,
                "p_idempotency_key": key,
                "p_request_fingerprint": fingerprint,
                "p_client_task_id": body.client_task_id,
                "p_assistant_message_id": body.assistant_message_id,
            },
        )
        try:
            result = query.execute()
        except RaiseException as exc:
            if exc.diag.message_primary not in {"SINGLE_FILE_TURN_NOT_EMPTY", "SINGLE_FILE_TURN_CLOSED"}:
                raise
            raise AppException(code=exc.diag.message_primary, message="单文件分析仅支持全新会话，请新建会话",
                               status_code=409) from exc
        data = result.data
        if not isinstance(data, dict) or not data.get("request_id"):
            raise AppException(
                code="IDEMPOTENCY_CLAIM_FAILED",
                message="消息请求状态初始化失败",
                status_code=500,
            )

        outcome = data.get("outcome")
        request_id = str(data["request_id"])
        logger.info(
            "Message idempotency claim | "
            f"user_id={self.user_id} | conversation_id={conversation_id} | "
            f"client_request_id={key} | outcome={outcome}"
        )
        if selection is not None and outcome == "admitted":
            from schemas.message import Message
            # Never replay prior content or model metadata, even if the grant remains active.
            status = {"pending": "pending", "running": "generating", "completed": "completed",
                      "paused": "interrupted", "cancelled": "interrupted"}.get(data.get("status"), "failed")
            return IdempotencyClaim(request_id=request_id, replay_response=GenerateResponse(
                task_id=data["task_id"], operation=body.operation, generation_type="chat",
                assistant_message=Message(id=str(data["assistant_message_id"]), conversation_id=conversation_id,
                                          role="assistant", status=status, content=[], created_at=data["created_at"])))
        if selection is not None and outcome in {"failed", "completed"}:
            raise AppException(code="SINGLE_FILE_REQUEST_UNAVAILABLE", message="原请求不可继续，请核对原单状态", status_code=409)
        if outcome == "claimed":
            return IdempotencyClaim(request_id=request_id)
        if outcome == "fingerprint_mismatch":
            raise AppException(
                code="IDEMPOTENCY_KEY_REUSED",
                message="同一请求标识不能用于不同的消息内容",
                status_code=422,
            )
        if outcome == "processing":
            raise AppException(
                code="IDEMPOTENCY_REQUEST_IN_PROGRESS",
                message="该消息正在处理中",
                status_code=409,
                details={"retry_after": 1},
            )
        if outcome == "completed":
            response_body = data.get("stored_response_body")
            if not isinstance(response_body, dict):
                raise AppException(
                    code="IDEMPOTENCY_REPLAY_INVALID",
                    message="消息请求的历史响应不可用",
                    status_code=500,
                )
            if response_body.get("kind") == "control":
                response = ConversationControlResponse.model_validate(response_body)
            else:
                response = GenerateResponse.model_validate(response_body)
            return IdempotencyClaim(request_id=request_id, replay_response=response)
        if outcome == "failed":
            self._raise_stored_failure(data)
        raise AppException(
            code="IDEMPOTENCY_STATE_INVALID",
            message="消息请求状态异常",
            status_code=500,
        )

    @staticmethod
    def build_fingerprint(conversation_id: str, body: GenerateRequest) -> str:
        """对稳定业务字段生成 SHA-256；运行时注入参数不参与。"""
        params = {
            key: value
            for key, value in (body.params or {}).items()
            if key not in _RUNTIME_PARAM_KEYS
        }
        payload = {
            "conversation_id": conversation_id,
            "operation": body.operation.value,
            "content": serialize_content_parts(body.content),
            "generation_type": body.generation_type.value if body.generation_type else None,
            "model": body.model,
            "params": params,
            "original_message_id": body.original_message_id,
            "assistant_message_id": body.assistant_message_id,
            "client_task_id": body.client_task_id,
        }
        if getattr(body, "single_file_ref", None) is not None:
            payload["single_file"] = {"mode": "single_file_v1", "reference": body.single_file_ref,
                                      "actions": ["read", "analysis"], "input_revision": 0}
        if body.knowledge_refs:
            payload["knowledge_refs"] = [r.model_dump(mode="json") for r in body.knowledge_refs]
        if body.skill_task_mode is not None:
            payload["skill_task_mode"] = body.skill_task_mode
        if body.selected_skill is not None:
            payload["selected_skill"] = body.selected_skill.model_dump()
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def complete(
        self,
        claim: IdempotencyClaim | None,
        response: GenerateResponse | ConversationControlResponse,
    ) -> None:
        if claim is None:
            return
        user_message = getattr(response, "user_message", None)
        user_message_id = user_message.id if user_message else None
        self._update(
            claim.request_id,
            {
                "status": "completed",
                "user_message_id": user_message_id,
                "response_status": 200,
                "response_body": response.model_dump(mode="json"),
                "error_code": None,
            },
        )

    def fail(self, claim: IdempotencyClaim | None, error: AppException) -> None:
        if claim is None:
            return
        self._update(
            claim.request_id,
            {
                "status": "failed",
                "response_status": error.status_code,
                "response_body": {
                    "error": {
                        "code": error.code,
                        "message": error.message,
                        "details": error.details,
                    }
                },
                "error_code": error.code,
            },
        )

    def fail_unexpected(
        self,
        claim: IdempotencyClaim | None,
        error: Exception,
    ) -> None:
        """最佳努力记录统一 500，且绝不覆盖原始异常。"""
        if claim is None:
            return
        try:
            self.fail(
                claim,
                AppException(
                    code="INTERNAL_SERVER_ERROR",
                    message="消息请求处理失败",
                    status_code=500,
                ),
            )
        except Exception as persistence_error:
            logger.error(
                "Message idempotency unexpected failure persistence failed | "
                f"user_id={self.user_id} | request_id={claim.request_id} | "
                f"original_error={type(error).__name__} | "
                f"persistence_error={type(persistence_error).__name__}"
            )

    def _update(self, request_id: str, values: dict[str, Any]) -> None:
        values["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.db.table("message_generation_requests").update(values).eq(
            "id", request_id
        ).execute()

    @staticmethod
    def _resolve_key(request: Request, body: GenerateRequest) -> str | None:
        header_key = request.headers.get("idempotency-key")
        body_key = body.client_request_id
        if header_key and body_key and header_key != body_key:
            raise AppException(
                code="IDEMPOTENCY_KEY_MISMATCH",
                message="请求头与请求体的幂等标识不一致",
                status_code=400,
            )
        return header_key or body_key

    @staticmethod
    def _raise_stored_failure(data: dict[str, Any]) -> None:
        response_body = data.get("stored_response_body")
        error = response_body.get("error") if isinstance(response_body, dict) else None
        if not isinstance(error, dict):
            raise AppException(
                code="IDEMPOTENCY_REPLAY_INVALID",
                message="消息请求的历史错误不可用",
                status_code=500,
            )
        raise AppException(
            code=str(error.get("code") or data.get("stored_error_code") or "REQUEST_FAILED"),
            message=str(error.get("message") or "消息请求失败"),
            status_code=int(data.get("stored_response_status") or 500),
            details=error.get("details") if isinstance(error.get("details"), dict) else {},
        )
