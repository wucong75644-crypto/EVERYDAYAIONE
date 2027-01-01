"""Chat 单工具执行结果的分类投递、审计与错误收口。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from loguru import logger

from schemas.websocket import build_tool_result
from services.agent.tool_audit import warn_audit_failure


@dataclass(frozen=True)
class ToolResultContext:
    task_id: str
    conversation_id: str
    message_id: str
    user_id: str
    tool_name: str
    tool_call_id: str
    turn: int
    args: dict[str, Any]
    elapsed_ms: int
    execution_context: Any = None


class ChatToolResultMixin:
    async def _process_tool_result(
        self,
        tool_call: dict[str, Any],
        result: Any,
        context: ToolResultContext,
    ) -> tuple:
        from schemas.multimodal import FileReadResult
        from services.agent.agent_result import AgentResult
        from services.scheduler.chat_task_manager import FormBlockResult
        from services.tools.result import ToolResult

        if isinstance(result, ToolResult):
            return await ChatToolResultMixin._process_unified_result(self, tool_call, result, context)
        if isinstance(result, AgentResult):
            return await ChatToolResultMixin._process_agent_result(
                self, tool_call, result, context,
            )
        if isinstance(result, FormBlockResult):
            return await ChatToolResultMixin._process_form_result(
                self, tool_call, result, context,
            )
        if isinstance(result, FileReadResult):
            return await ChatToolResultMixin._process_file_read_result(
                self, tool_call, result, context,
            )
        return await ChatToolResultMixin._process_string_result(
            self, tool_call, result, context,
        )

    async def _process_unified_result(self, tool_call, result, context) -> tuple:
        from services.agent.tool_result_envelope import wrap_for_erp_agent, PERSISTED_OUTPUT_TAG

        # Cancellation must never turn into a success block or ordinary error.
        if result.execution.cancelled:
            result.model_content("chat")
        if result.outcome == "uncertain":
            self._tool_result_stop_reason = result.display["text"]
        if context.tool_name == "plan_ecommerce_images":
            from services.agent.image.ecommerce_planner.recovery import model_projection
            projection = model_projection(result.metadata)
            from services.agent.image.ecommerce_planner.arguments import PlannerArgumentValidationError
            if isinstance(result.exception, PlannerArgumentValidationError):
                projection = None  # The typed pre-dispatch exception already projects its full receipt.
            if projection:
                original = result.model_content("chat")
                if isinstance(original, list):
                    content = [*original, {"type": "text", "text": projection}]
                else:
                    content = str(original) + "\n" + projection
                result = result.with_model_content("chat", content)
        display = result.display["text"]
        # Progress is sent before the chat transcript is assembled, including cache hits.
        from services.tools.resource_access import computation_view, workspace_result
        from services.file_resources import workspace_view
        sources = result.workspace_sources
        facts = result.business_facts()
        view = None
        if result.kind == 'agent' and context.tool_name in ('file_analyze', 'code_execute'):
            view = computation_view(context.execution_context, sources,
                                    kernel=context.tool_name == 'code_execute',
                                    isolated=result.metadata.get('isolated_file_analysis') is True)
        elif not result.is_failure and (sources or workspace_result(context.tool_name)):
            view = workspace_view(context.execution_context, sources)
        if view and view.replacement is not None:
            display = view.replacement
            if view.protected_output:
                result = result.with_model_content("chat", display)
            if not view.verified_empty:
                from services.tools.business_facts import restricted_facts
                facts = restricted_facts()
        ChatToolResultMixin._stage_change_set(self, result.metadata)
        fields = result.audit_fields()
        if result.display["terminal_form"]:
            self._pending_form_block = result.artifacts.form
            self._terminal_form_pending = True
        if result.kind == "string":
            content = wrap_for_erp_agent(context.tool_name, result.model_content("chat"))
            truncated = PERSISTED_OUTPUT_TAG in content or "⚠ 输出过长" in content
            result = result.with_model_content("chat", content, truncated=truncated)
            fields["result_length"] = len(content)
            fields["truncated"] = result.audit_fields()["truncated"]
        elif result.exception is not None:
            fields["result_length"] = len(result.model_content("chat"))
        ChatToolResultMixin._audit_tool_result(
            self, context, fields["result_length"], fields["status"], fields["truncated"],
            is_cached=fields["cached"], execution=fields["execution"],
            mcp_audit=fields,
        )
        from services.handlers.tool_digest import execution_status
        from services.public_tool_steps import public_step
        from services.tools.mcp_resource import result_files
        preview = public_step(dict(type="tool_step", status="error" if result.is_failure else "completed",
                                   output=display, execution_status=execution_status(result),
                                   error_category=result.error.category if result.error else None,
                                   business_facts=facts))
        await ChatToolResultMixin._send_tool_result(
            self, context, not result.is_failure, preview.get("output", "")[:100],
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, not result.is_failure, display, refinement=execution_status(result),
            business_facts=facts, result_files=result_files(result), error_category=preview.get("error_category"),
        )
        return tool_call, result, result.is_failure, display

    async def _process_agent_result(
        self,
        tool_call: dict[str, Any],
        result: Any,
        context: ToolResultContext,
    ) -> tuple:
        from services.handlers.chat_generate_mixin import extract_display_text

        display = extract_display_text(result)
        ChatToolResultMixin._stage_change_set(self, result.metadata)
        await ChatToolResultMixin._send_tool_result(
            self, context, not result.is_failure, "",
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, not result.is_failure, display, business_facts=result.business_facts(),
        )
        ChatToolResultMixin._audit_tool_result(
            self, context, len(result.summary), result.status,
        )
        return tool_call, result, result.is_failure, display

    def _stage_change_set(self, metadata: dict[str, Any]) -> None:
        """Messages reference the authoritative ChangeSet; they do not own its state."""
        proposal = metadata.get("skill_chat_proposal")
        if isinstance(proposal, dict) and isinstance(proposal.get("id"), str) and proposal["id"]:
            pending = self.__dict__.setdefault("_pending_change_set_blocks", [])
            reference = {"type": "skill_proposal", "proposal_id": proposal["id"],
                         "title": proposal.get("name")}
            if not any(block.get("type") == "skill_proposal"
                       and block.get("proposal_id") == proposal["id"] for block in pending):
                pending.append(reference)
            self._terminal_change_set_pending = True
            return
        change = metadata.get("change_set")
        if not isinstance(change, dict) or not isinstance(change.get("id"), str) or not change["id"]:
            return
        pending = self.__dict__.setdefault("_pending_change_set_blocks", [])
        reference = {"type": "changeset", "change_set_id": change["id"]}
        if isinstance(change.get("resource_type"), str):
            reference["resource_type"] = change["resource_type"]
        if not any(block["change_set_id"] == change["id"] for block in pending):
            pending.append(reference)
        # A proposal or applied receipt is the final delivery for this operation.
        # A further model round must not turn "proposed" into "applied".
        self._terminal_change_set_pending = True

    async def _process_form_result(
        self,
        tool_call: dict[str, Any],
        result: Any,
        context: ToolResultContext,
    ) -> tuple:
        self._pending_form_block = result.form
        # 表单本身就是此轮面向用户的最终交付。继续请求模型只会生成
        # 与结构化表单重复、且无法与表单状态保持一致的说明文字。
        self._terminal_form_pending = True
        display = "表单已展示"
        await ChatToolResultMixin._send_tool_result(
            self, context, True, display,
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, True, display,
        )
        ChatToolResultMixin._audit_tool_result(
            self, context, len(json.dumps(result.form)), "success",
        )
        return tool_call, result.llm_hint, False, display

    async def _process_file_read_result(
        self,
        tool_call: dict[str, Any],
        result: Any,
        context: ToolResultContext,
    ) -> tuple:
        from services.handlers.chat_generate_mixin import extract_display_text

        display = extract_display_text(result)
        await ChatToolResultMixin._send_tool_result(
            self, context, True, "",
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, True, display,
        )
        ChatToolResultMixin._audit_tool_result(
            self, context, len(result.text), "success",
        )
        return tool_call, result, False, display

    async def _process_string_result(
        self,
        tool_call: dict[str, Any],
        result: Any,
        context: ToolResultContext,
    ) -> tuple:
        from services.agent.tool_result_envelope import (
            PERSISTED_OUTPUT_TAG,
            wrap_for_erp_agent,
        )
        from services.handlers.chat_generate_mixin import extract_display_text

        display = extract_display_text(result)
        wrapped = wrap_for_erp_agent(context.tool_name, result)
        truncated = bool(
            wrapped and (
                PERSISTED_OUTPUT_TAG in wrapped
                or "⚠ 输出过长" in wrapped
            )
        )
        await ChatToolResultMixin._send_tool_result(
            self, context, True, "",
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, True, display,
        )
        ChatToolResultMixin._audit_tool_result(
            self, context, len(wrapped), "success", truncated,
        )
        return tool_call, wrapped, False, display

    async def _process_tool_exception(
        self,
        tool_call: dict[str, Any],
        error: Exception,
        context: ToolResultContext,
    ) -> tuple:
        logger.error(
            f"Tool execution error | tool={context.tool_name} "
            f"| task={context.task_id} | error={error}"
        )
        from services.tools.feedback import classify, feedback
        code = classify(error)
        error_message = feedback(code, "uncertain", model=True)
        display = feedback(code, "uncertain")
        await ChatToolResultMixin._send_tool_result(
            self, context, False, display[:100],
        )
        await ChatToolResultMixin._finish_tool_step(
            self, context, False, display,
        )
        ChatToolResultMixin._audit_tool_result(
            self, context, len(error_message), "error",
        )
        return tool_call, error_message, True, display

    async def _send_tool_result(
        self,
        context: ToolResultContext,
        success: bool,
        summary: str,
    ) -> None:
        sink = self.__dict__.get("_execution_sink")
        on_tool_result = getattr(sink, "on_tool_result", None)
        if on_tool_result is not None:
            await on_tool_result(
                tool_name=context.tool_name,
                tool_call_id=context.tool_call_id,
                success=success,
                summary=summary,
                turn=context.turn,
            )
            return
        from services.handlers import chat_tool_mixin

        await chat_tool_mixin.ws_manager.send_to_task_or_user(
            context.task_id,
            context.user_id,
            build_tool_result(
                task_id=context.task_id,
                conversation_id=context.conversation_id,
                message_id=context.message_id,
                tool_name=context.tool_name,
                tool_call_id=context.tool_call_id,
                success=success,
                summary=summary,
                turn=context.turn,
            ),
            org_id=self.org_id,
        )

    async def _finish_tool_step(
        self,
        context: ToolResultContext,
        success: bool,
        output: str,
        *, refinement: str | None = None, business_facts: dict | None = None, result_files=None,
        error_category: str | None = None,
    ) -> None:
        from services.handlers.chat.tool_loop import wait_for_start_update
        await wait_for_start_update(context.tool_call_id)
        await self._push_tool_step_update(
            context.task_id,
            context.conversation_id,
            context.message_id,
            context.user_id,
            context.tool_name,
            context.tool_call_id,
            success=success,
            output=output,
            elapsed_ms=context.elapsed_ms,
            **({"error_category": error_category} if error_category else {}),
            **({"result_files": result_files} if result_files else {}),
            **({"refinement": refinement} if refinement else {}),
            **({"business_facts": business_facts} if business_facts else {}),
        )

    def _audit_tool_result(
        self,
        context: ToolResultContext,
        result_length: int,
        status: str,
        truncated: bool = False,
        *, is_cached: bool | None = None, execution: dict | None = None,
        mcp_audit: dict | None = None,
    ) -> None:
        try:
            self._emit_tool_audit(
                context.task_id, context.conversation_id, context.user_id,
                context.tool_name, context.tool_call_id, context.turn, context.args,
                result_length, context.elapsed_ms, status, truncated,
                **({"is_cached": is_cached} if is_cached is not None else {}),
                **({"execution": execution} if execution is not None else {}),
                **({"mcp_audit": mcp_audit} if mcp_audit is not None else {}),
            )
        except Exception as error:
            warn_audit_failure("dispatch", context.task_id, context.tool_call_id, error)
