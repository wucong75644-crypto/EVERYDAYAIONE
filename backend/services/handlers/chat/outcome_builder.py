"""将 Chat 执行过程中的内容块转换为稳定的消息协议。"""

from __future__ import annotations

from typing import Any

from schemas.message import (
    ChartPart,
    ChangeSetPart,
    ContentPart,
    DiagramPart,
    EcomPlanPart,
    FilePart,
    FormPart,
    ImagePart,
    InterruptMarkerPart,
    TablePart,
    TextPart,
    ThinkingPart,
    ToolResultPart,
    ToolStepPart,
    SkillStepPart,
    SkillProposalPart,
)


def append_final_turn_blocks(
    blocks: list[dict[str, Any]],
    *,
    thinking: str,
    thinking_committed: bool,
    thinking_duration_ms: int,
    text: str,
) -> None:
    """按原流式时序将最后一轮尚未收割的 thinking/text 追加到块列表。"""
    if thinking and not thinking_committed:
        blocks.append(
            {
                "type": "thinking",
                "text": thinking,
                "duration_ms": thinking_duration_ms,
            }
        )
    if text:
        blocks.append({"type": "text", "text": text})


def build_content_parts(
    blocks: list[dict[str, Any]],
    *,
    fallback_text: str,
    fallback_thinking: str = "",
    fallback_thinking_duration_ms: int | None = None,
) -> list[ContentPart]:
    """从可信内部内容块构建 ContentPart；普通文本不会被扫描成媒体。"""
    if not blocks:
        parts: list[ContentPart] = [TextPart(text=fallback_text)]
        if fallback_thinking:
            parts.insert(
                0,
                ThinkingPart(
                    text=fallback_thinking,
                    duration_ms=fallback_thinking_duration_ms,
                ),
            )
        return parts

    parts = []
    for block in blocks:
        part = _build_part(block)
        if part is not None:
            parts.append(part)
    return parts


def _build_part(block: dict[str, Any]) -> ContentPart | None:
    block_type = block.get("type")
    if block_type == "thinking":
        return ThinkingPart(
            text=block["text"],
            duration_ms=block.get("duration_ms"),
        )
    if block_type == "text":
        return TextPart(text=block["text"], content_artifact_id=block.get("content_artifact_id"),
                        content_incomplete=block.get("content_incomplete"),
                        content_delivery_id=block.get("content_delivery_id"))
    if block_type == "ecom_plan":
        return EcomPlanPart(**block)
    if block_type == "task_progress":
        from schemas.message import TaskProgressPart
        return TaskProgressPart(**block)
    if block_type == "skill_step":
        return SkillStepPart(**block)
    if block_type == "tool_step":
        if block.get("internal_image_repair"):
            return None
        from services.task_execution.model_directed import RETIRED_IMAGE_SAVE
        if block.get("tool_name") in {RETIRED_IMAGE_SAVE, "get_conversation_context"}:
            return None
        from services.public_tool_steps import public_step
        public = public_step(block)
        return ToolStepPart(
            error_category=public.get('error_category'),
            resolution_kind=public.get('resolution_kind'),
            resolves_tool_call_ids=public.get('resolves_tool_call_ids'),
            tool_name=block["tool_name"],
            tool_call_id=block["tool_call_id"],
            status=block.get("status", "completed"),
            execution_status=block.get("execution_status"),
            business_facts=block.get("business_facts"),
            result_files=block.get("result_files"),
            input=block.get("input"),
            code=block.get("code"),
            output=block.get("output"),
            elapsed_ms=block.get("elapsed_ms"),
        )
    if block_type == "tool_result":
        return ToolResultPart(
            tool_name=block["tool_name"],
            text=block["text"],
            files=block.get("files", []),
        )
    if block_type == "image":
        return ImagePart(
            url=block.get("url"),
            alt=block.get("alt"),
            width=block.get("width"),
            height=block.get("height"),
            failed=block.get("failed"),
            error=block.get("error"),
            retry_context=block.get("retry_context"),
            source_message_id=block.get("source_message_id"),
            source_content_index=block.get("source_content_index"),
        )
    if block_type == "file":
        return FilePart(
            url=block["url"],
            name=block["name"],
            mime_type=block["mime_type"],
            size=block.get("size"),
            workspace_path=block.get("workspace_path"),
        )
    if block_type == "chart":
        return ChartPart(
            option=block["option"],
            title=block.get("title", ""),
            chart_type=block.get("chart_type", ""),
            spec_format=block.get("spec_format", "echarts"),
        )
    if block_type == "diagram":
        return DiagramPart(
            format=block.get("format", "mermaid"),
            source=block["source"],
            title=block.get("title", ""),
        )
    if block_type == "table":
        return TablePart(
            title=block.get("title", ""),
            columns=block.get("columns", []),
            rows=block.get("rows", []),
            truncated=block.get("truncated", False),
            cell_styles=block.get("cell_styles"),
        )
    if block_type == "interrupt_marker":
        return InterruptMarkerPart(
            interrupted_at=block["interrupted_at"],
            reason=block["reason"],
        )
    if block_type == "changeset":
        return ChangeSetPart(**block)
    if block_type == "skill_proposal":
        return SkillProposalPart(**block)
    if block_type == "form":
        return FormPart(**block)
    return None
