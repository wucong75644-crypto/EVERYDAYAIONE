"""Lossless in-process envelope. No serialization, delivery, cache or audit writes.

Original objects are retained, including runtime-only metadata. Projections are
lazy so wrapping cannot introduce serialization failures into legacy execution.
This is deliberately NOT a persistence payload (block 06 owns that contract).
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4
from dataclasses import dataclass, field, replace
from typing import Any

from .feedback import FEEDBACK, ModelArgumentError, classify, denial_code, feedback
from .context import ToolContext
from .policy import ToolCall, ToolDecision


class UncertainToolInvocationError(PermissionError):
    """A previous invocation may have performed external effects; never redo it."""


@dataclass(frozen=True)
class ToolExecutionMetadata:
    status: str  # not_started / succeeded (returned, including business errors) / failed / uncertain
    handler_started: bool
    effects: tuple[str, ...]
    elapsed_ms: int
    attempts: int
    cancelled: bool = False
    cached: bool = False
    replayed: bool = False


@dataclass(frozen=True)
class ToolError:
    message: str
    kind: str
    retryable: bool | None = None  # original handler hint, not authorization to retry
    safe_to_retry: bool = False
    retry_context: Any = None

    @property
    def category(self) -> str:
        """A16 looks up kind with the call context. Category is only for grouping."""
        return FEEDBACK[self.kind][0] if self.kind in FEEDBACK else "tool"


@dataclass(frozen=True)
class ToolArtifacts:
    file_ref: Any = None
    emit_payloads: Any = field(default_factory=list)
    image_url: str = ""
    form: Any = None
    data: Any = None
    columns: Any = None


@dataclass(frozen=True)
class ToolResult:
    raw: Any
    kind: str
    status: str
    decision: ToolDecision
    execution: ToolExecutionMetadata
    audit: dict[str, Any]
    error: ToolError | None = None
    exception: BaseException | None = field(default=None, repr=False)
    model_overrides: dict[str, Any] = field(default_factory=dict, repr=False)
    # Legacy cache provenance is process-local, never invented historical audit.
    artifact_cache_source: str | None = field(default=None, repr=False)
    # Comparison evidence for this live read only. Never a grant or a replay key.
    resource_revision: str | None = field(default=None, repr=False, compare=False)

    # Opaque per-attempt correlation, separate from legacy audit and invocation IDs.
    receipt_id: str | None = field(default_factory=lambda: uuid4().hex, repr=False, compare=False)

    def business_facts(self) -> dict[str, Any]:
        from services.tools.business_facts import tool_facts
        return tool_facts(self)

    @property
    def artifact_source(self) -> tuple | None:
        """Identity of the execution that produced the artifacts, not this reuse."""
        if self.artifact_cache_source is not None:
            return ("cache", self.artifact_cache_source)
        source = self.audit.get("origin", self.audit)
        if not isinstance(source, dict) or not source.get("tool_call_id"):
            return None
        return tuple(source.get(key) for key in (
            "actor_user_id", "workspace_owner_id", "org_id", "task_id",
            "conversation_id", "tool_name", "tool_call_id",
        ))

    @classmethod
    def wrap(
        cls, raw: Any, *, call: ToolCall, context: ToolContext, decision: ToolDecision,
        elapsed_ms: int = 0,
    ) -> ToolResult:
        from schemas.multimodal import FileReadResult
        from services.agent.agent_result import AgentResult
        from services.scheduler.chat_task_manager import FormBlockResult

        if isinstance(raw, AgentResult):
            kind, status, length = "agent", raw.status, len(raw.summary)
        elif isinstance(raw, FileReadResult):
            kind, status, length = "file_read", "success", len(raw.text)
        elif isinstance(raw, FormBlockResult):
            kind, status, length = "form", "success", None
        elif isinstance(raw, str):
            kind, status, length = "string", "success", len(raw)
        else:
            raise TypeError(f"Unsupported tool result: {type(raw).__name__}")
        error = None
        if kind == "agent" and raw.is_failure:
            hint = raw.metadata.get("retryable")
            retryable = hint if type(hint) is bool else None
            # A returned rejection is a completed handler, not a dispatch exception.
            from .business_facts import agent_facts
            stage = agent_facts(raw, tool_name=call.name).get("submission_state")
            code = str(status)
            if raw.metadata.get("accepted") is False and stage == "not_accepted":
                code = "TOOL_NOT_ACCEPTED"
            elif stage == "uncertain":
                code = "TOOL_OUTCOME_UNKNOWN"
            public_code = raw.metadata.get("public_error_code")
            if isinstance(public_code, str) and public_code in FEEDBACK:
                if public_code != "TOOL_NOT_ACCEPTED" or stage == "not_accepted":
                    code = public_code
            error = ToolError(
                raw.summary if code in FEEDBACK else raw.error_message, code, retryable,
                retryable is True and decision.effects == ("none",) and code not in FEEDBACK,
                raw.metadata.get("retry_context"),
            )
        return cls(
            raw, kind, status, decision,
            ToolExecutionMetadata("succeeded", True, decision.effects, elapsed_ms, 1),
            cls._audit(call, context, status, elapsed_ms, length, raw if kind == "agent" else None),
            error,
        )

    @classmethod
    def from_exception(
        cls, error: BaseException, *, call: ToolCall, context: ToolContext,
        decision: ToolDecision, handler_started: bool, elapsed_ms: int = 0,
    ) -> ToolResult:
        if not isinstance(error, (Exception, asyncio.CancelledError)):
            raise error
        from .argument_validation import ToolArgumentValidationError
        from .mcp_boundary import MCPError, MCPTimeoutError
        from .resource_access import ResourceAccessError
        from services.file_resources import FileTargetError

        # Only these domain exceptions own a public receipt contract.
        receipt = isinstance(error, (
            MCPError, MCPTimeoutError, ToolArgumentValidationError,
            ModelArgumentError, ResourceAccessError, FileTargetError,
        ))
        if call.name == 'plan_ecommerce_images' and isinstance(error, ValueError):
            from services.agent.image.ecommerce_planner.arguments import PlannerArgumentValidationError
            receipt = receipt or isinstance(error, PlannerArgumentValidationError)
        code = error.code if receipt else classify(error, handler_started=handler_started)
        cancelled = isinstance(error, asyncio.CancelledError)
        status = "cancelled" if cancelled else "timeout" if isinstance(error, TimeoutError) else "error"
        execution_status = "not_started" if not handler_started else (
            "failed" if decision.effects == ("none",) else "uncertain"
        )
        if code in {"TOOL_PREVIOUS_UNCERTAIN", "TOOL_ACCEPTANCE_UNKNOWN"}:
            execution_status = "uncertain"
        message = feedback(code, execution_status) if code in FEEDBACK else str(error)
        if isinstance(error, FileTargetError) and error.target:
            # Persist only the guarded relative label in the public receipt.
            message += " 目标=" + json.dumps(error.target[2], ensure_ascii=False)
        return cls(
            None, "exception", status, decision,
            ToolExecutionMetadata(execution_status, handler_started, decision.effects,
                                  elapsed_ms, int(handler_started), cancelled),
            cls._audit(call, context, status, elapsed_ms, None),
            ToolError(message, code,
                      retry_context={"recovery_action": error.recovery, "effective_scope": error.scope}
                      if isinstance(error, (ResourceAccessError, FileTargetError)) else None), error,
        )

    @classmethod
    def not_executed(
        cls, *, call: ToolCall, context: ToolContext, decision: ToolDecision,
    ) -> ToolResult:
        status = "confirmation_required" if decision.outcome == "require_confirmation" else "denied"
        error = (ValueError(f"Unknown sync tool: {call.name}") if decision.reason == "unknown_tool"
                 else PermissionError(f"Tool execution not allowed: {decision.reason}"))
        if decision.reason == "invalid_agent_reach_url":
            error = ValueError(
                "agent_reach 未执行：url 需要完整公开 HTTP/HTTPS 网页地址。"
                "如目标是工作区附件，请按附件 action 读取，普通 TXT 用 code_execute 和工作区相对路径。"
            )
        elif decision.reason == "invalid_web_link_reference":
            error = ValueError(
                "agent_reach 未执行：url_ref 只接收当前会话登记的网页引用，且不能与 url 同时提供。"
                "工作区附件请按该附件的 action 读取。"
            )
        elif decision.reason.startswith("RESOURCE_"):
            from .resource_access import ResourceAccessError
            error = ResourceAccessError(decision.reason,
                "当前任务没有可验证的该动作文件授权。请先指定获准资源；不要改 scope 或换文件重试。")
        result = cls.from_exception(error, call=call, context=context, decision=decision, handler_started=False)
        if decision.reason in {"invalid_agent_reach_url", "invalid_web_link_reference"}:
            result = replace(result, error=ToolError(str(error), "TOOL_ARGUMENTS_INVALID"))
        elif result.error.kind == "TOOL_EXECUTION_FAILED":
            code = denial_code(decision)
            hints = ({"partial_read": True} if code == "REQUEST_ACTION_RESTRICTED"
                     and context.action_limit == "partial_read" else None)
            result = replace(result, error=ToolError(feedback(code, "not_started"), code, retry_context=hints))
        return cls(result.raw, result.kind, status, decision, result.execution,
                   {**result.audit, "status": status}, result.error, error)

    @staticmethod
    def _audit(call, context, status, elapsed_ms, length, agent=None) -> dict[str, Any]:
        return {
            "tool_name": call.name, "tool_call_id": call.call_id,
            "actor_user_id": context.actor_user_id, "workspace_owner_id": context.workspace_owner_id,
            "org_id": context.org_id, "conversation_id": context.conversation_id, "task_id": context.task_id,
            "args": call.arguments, "status": status, "elapsed_ms": elapsed_ms,
            "result_length": length, "truncated": False, "cached": False,
            "tokens_used": agent.tokens_used if agent is not None else 0,
            "source": agent.source if agent is not None else "",
            "metadata": agent.metadata if agent is not None else {},
        }

    def to_legacy(self) -> Any:
        """Exact original object or original exception, including cancellation."""
        if self.exception is not None:
            raise self.exception
        return self.raw

    @property
    def is_failure(self) -> bool:
        return self.exception is not None or (self.kind == "agent" and self.raw.is_failure)

    @property
    def outcome(self) -> str:
        """Public business outcome. A returned handler can report a rejected write."""
        if self.kind == "agent" and self.is_failure:
            stage = self.business_facts().get("submission_state")
            if stage in ("uncertain", "not_started", "failed", "not_dispatched", "not_accepted"):
                return stage
            return "error"
        return self.execution.status

    @property
    def recovery_code(self):
        """Public follow-up key, independent of whether the handler returned normally."""
        if self.error:
            return self.error.kind
        if self.status == 'partial':
            code = self.metadata.get('public_error_code')
            if isinstance(code, str) and code in FEEDBACK:
                return code
        if self.status == 'success' and self.business_facts().get('submission_state') == 'confirmation_required':
            return 'TOOL_CONFIRMATION_REQUIRED'
        return None

    def model_content(self, consumer: str) -> Any:
        """Original pre-truncation projection; Chat image injection remains separate."""
        if consumer not in {"chat", "tool_loop"}:
            raise ValueError(f"Unknown model consumer: {consumer}")
        if self.execution.cancelled:
            raise self.exception or asyncio.CancelledError()
        if self.exception is not None:
            return self.public_failure(model=True)
        if consumer in self.model_overrides:
            return self.model_overrides[consumer]
        raw = self.raw
        if self.kind == "agent":
            content = raw.to_message_content() if consumer == "chat" else raw.to_tool_content()
            code = self.recovery_code
            if code in FEEDBACK:
                stage = self.outcome if self.error else ('partial' if self.status == 'partial' else 'confirmation_required')
                marker = f"[{code} outcome={stage}]"
                return [*content, {"type": "text", "text": marker}] if isinstance(content, list) else marker + " " + content
            if self.error and self.status == "error":
                # Only expose known actions. Never project arbitrary metadata or grant a retry.
                action = raw.metadata.get("suggested_action")
                if action in ("ask_user", "escalate", "check_state", "retry_after_delay", "retry_immediately"):
                    if action.startswith("retry_") and not self.error.safe_to_retry:
                        action = "check_state"
                    hint = f"[outcome=error suggested_action={action}]"
                    if action == "check_state":
                        hint += " 先核实已有结果和本轮权限，勿自动重复执行。仅按本轮已提供的查询入口和原回执核查，缺少入口或凭据时明确告知无法核实。"
                    return [*content, {"type": "text", "text": hint}] if isinstance(content, list) else hint + " " + content
            return content
        if self.kind == "file_read":
            return raw.text
        if self.kind == "form":
            return raw.llm_hint
        return str(raw)

    def with_model_content(
        self, consumer: str, content: Any, *, truncated: bool | None = None,
    ) -> ToolResult:
        """Staging changes only the model projection, never the original artifacts."""
        audit = self.audit if truncated is None else {**self.audit, "truncated": truncated}
        return replace(self, model_overrides={**self.model_overrides, consumer: content}, audit=audit)

    def public_failure(self, *, model=False):
        code = self.error.kind
        if self.kind == "agent":
            return self.model_content("tool_loop") if model else self.raw.summary
        if code == "TOOL_ARGUMENTS_INVALID":
            return ("[TOOL_ARGUMENTS_INVALID] " if model else "") + self.error.message
        if code in FEEDBACK:
            message = feedback(code, self.execution.status, model=model)
            if code == "REQUEST_ACTION_RESTRICTED" and self.error.retry_context == {"partial_read": True}:
                message += "本轮只允许局部读取。请使用能限定范围的方法，或请用户提供所需片段。"
            return message
        # Project the same public receipt on replay. Hints never authorize execution.
        hints = self.error.retry_context
        if model and self.kind == "exception" and code.startswith("RESOURCE_") and isinstance(hints, dict):
            action = hints.get("recovery_action")
            scope = hints.get("effective_scope")
            if action in ("stop", "select_scope", "select_resource", "search_again"):
                label = f"scope={scope} " if scope in ("workspace", "current") else ""
                return f"[{label}recovery_action={action}] " + self.error.message + self.uncertainty_notice
        return self.error.message + self.uncertainty_notice

    @property
    def uncertainty_notice(self) -> str:
        return (" 外部执行结果尚未确定，请核验实际结果后再继续，不要重复执行。"
                if self.execution.status == "uncertain" else "")

    def collect_payloads(self, consumer: str) -> list[dict[str, Any]]:
        from services.handlers.emit_payloads import collect_agent_result_payloads

        if consumer not in {"chat", "tool_loop"}:
            raise ValueError(f"Unknown display consumer: {consumer}")
        if self.kind != "agent":
            return []
        if consumer == "chat" and self.audit["tool_name"] == "erp_agent":
            return [p for p in self.artifacts.emit_payloads
                    if isinstance(p, dict) and p.get("kind") != "table"]
        return collect_agent_result_payloads(self.raw)

    def legacy_persistence_value(self) -> Any:
        """Legacy write-mode projection retained for reader-first rollout.

        Keep its exact AgentResult/scalar/json/error contract. In particular,
        never let the old serializer stringify this in-memory envelope.
        """
        if self.exception is not None:
            return {"kind": "error", "summary": self.public_failure(model=True)[:2000],
                    "public_error_code": self.error.kind, "execution": self.execution.status}
        return self.raw

    def validation_issues(self) -> list[str]:
        return self.raw.validate() if self.kind == "agent" else []

    @property
    def workspace_sources(self):
        if self.kind == "file_read" and self.raw._resource_ref:
            return {"list": [self.raw._resource_ref]}
        from services.file_resources import result_sources
        return result_sources(self.raw)

    @property
    def model_image_blocks(self) -> list[dict[str, Any]]:
        if self.kind == "file_read" and self.raw.type == "image" and self.raw.image_url:
            return [{"type": "image_url", "image_url": {"url": self.raw.image_url}}]
        return []

    @property
    def display(self) -> dict[str, Any]:
        if self.kind == "agent":
            return {"text": self.raw.summary or "", "thinking_text": self.raw.thinking_text,
                    "format": self.raw.format, "terminal_form": False}
        if self.kind == "file_read":
            return {"text": self.raw.text or "", "image_url": self.raw.image_url, "terminal_form": False}
        if self.kind == "form":
            return {"text": "表单已展示", "form": self.raw.form, "terminal_form": True}
        return {"text": self.public_failure() if self.exception is not None else self.raw, "terminal_form": False}

    @property
    def artifacts(self) -> ToolArtifacts:
        if self.kind == "agent":
            return ToolArtifacts(file_ref=self.raw.file_ref, emit_payloads=self.raw.emit_payloads,
                                 data=self.raw.data, columns=self.raw.columns)
        if self.kind == "file_read":
            return ToolArtifacts(image_url=self.raw.image_url if self.raw.type == "image" else "")
        if self.kind == "form":
            return ToolArtifacts(form=self.raw.form)
        return ToolArtifacts()

    @property
    def metadata(self) -> dict[str, Any]:
        return self.raw.metadata if self.kind == "agent" else {}

    @property
    def agent_context(self) -> dict[str, Any]:
        if self.kind != "agent":
            return {}
        return {name: getattr(self.raw, name) for name in (
            "source", "tokens_used", "confidence", "insights", "follow_up", "thinking_text",
        )}

    @property
    def chargeable_tokens(self) -> int:
        """Historical token facts survive reuse, but are never charged again."""
        return 0 if self.execution.cached or self.execution.replayed else self.agent_context.get("tokens_used", 0)

    def reused(self, *, call, context, decision, cached=False, replayed=False):
        audit = self._audit(call, context, self.status, 0, self.audit.get("result_length"),
                            self.raw if self.kind == "agent" else None)
        if "origin" in self.audit:
            audit["origin"] = self.audit["origin"]
        audit.update(truncated=self.audit.get("truncated", False),
                     payload_version=self.audit.get("payload_version", 0))
        return replace(self, decision=decision, audit=audit, execution=replace(
            self.execution, handler_started=False, attempts=0, elapsed_ms=0,
            cached=cached, replayed=replayed,
        ))

    def audit_fields(self) -> dict[str, Any]:
        """Pre-delivery facts for the existing writer; no write or dedup occurs here."""
        fields = dict(self.audit)
        fields["cached"] = self.execution.cached
        fields["execution"] = {
            "status": self.execution.status, "handler_started": self.execution.handler_started,
            "attempts": self.execution.attempts, "cached": self.execution.cached,
            "replayed": self.execution.replayed, "cancelled": self.execution.cancelled,
            "effects": list(self.execution.effects), "source": self.agent_context.get("source", ""),
            "original_tokens": self.agent_context.get("tokens_used", 0),
            "chargeable_tokens": self.chargeable_tokens,
            "payload_version": self.audit.get("payload_version", 0),
        }
        if self.kind == "form":
            fields["result_length"] = len(json.dumps(self.raw.form))
        return fields
