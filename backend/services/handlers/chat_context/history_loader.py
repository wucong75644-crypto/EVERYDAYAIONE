"""对话历史加载（token 预算驱动）。

Phase 1 重写：替代旧的固定 10 条滑窗，改为 token 预算驱动。
- token 没满 → 尽可能多加载历史
- token 满了 → 才停止加载
- 分批查 DB（每批 20 条），短对话只查一次
设计文档：docs/document/TECH_上下文工程重构.md §四
"""

import json
import re
from typing import Any, Dict, List, Optional

from loguru import logger

from services.handlers.chat_context.content_extractors import (
    extract_interrupt_marker,
    extract_oai_messages_from_content,
    extract_text_from_content,
)
from services.handlers.interrupt_anchor import (
    TASK_RESUMPTION_TEMPLATE,
    fix_orphan_tool_calls,
)
from .history_outcomes import completed_steps, project_completed_assistant


def _build_history_query(
    db: Any,
    conversation_id: str,
    base_revision: Optional[int],
) -> Any:
    """构造 legacy 或固定 revision 的历史查询。"""
    query = (
        db.table("messages")
        .select(
            "id, role, content, status, created_at, generation_params, "
            "context_revision, message_kind"
        )
        .eq("conversation_id", conversation_id)
        .in_("status", ["completed", "interrupted", "failed"])
        .eq("(status <> 'failed' OR generation_params->>'origin' = 'chat_image')", True)
        .in_("role", ["user", "assistant"])
    )
    if base_revision is not None:
        query = (
            query.eq("message_kind", "conversation")
            .lte("context_revision", base_revision)
        )
    return query


def _append_image_locators(messages, row, *, org_id=None, visible_indices=()):
    if not row.get("id"):
        return  # Legacy non-persisted caller fixtures have no selectable source.
    from .image_sources import content_parts, image_sources, format_image_sources
    sources = row.get("_trusted_image_sources")
    if sources is None:
        sources = image_sources(row, org_id)
    projected_sources = [
        {**source, "visually_present": source.get("content_index") in visible_indices}
        for source in sources
    ]
    image_text = format_image_sources(projected_sources)
    text = image_text
    import hashlib
    text_sources = [{'message_id': str(row['id']), 'content_index': i, 'role': row['role'],
                     'context_revision': row.get('context_revision'), 'chars': len(part['text']),
                     'sha256': hashlib.sha256(part['text'].encode()).hexdigest()}
                    for i, part in enumerate(content_parts(row.get('content')))
                    if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str) and part['text']]
    if text_sources:
        text = ('正文来源定位（与图片reference分开；供读取和理解历史；执行已登记内容使用content_source）：\n'
                + json.dumps(text_sources, ensure_ascii=False) + ('\n' + text if text else ''))
    if not text:
        return
    target = next((message for message in reversed(messages)
                   if message.get("role") == row["role"] and message.get("content") is not None), None)
    if target is None:
        messages.append({"role": row["role"], "content": text})
    elif isinstance(target["content"], list):
        target["content"].append({"type": "text", "text": text})
    else:
        target["content"] += "\n\n" + text
    if image_text:
        (target if target is not None else messages[-1])['_image_locator_projection'] = {
            'text': image_text, 'sources': projected_sources}


def _row_to_oai_messages(
    row: Dict[str, Any],
    remaining_images: int,
    preserve_tool_protocol: bool = False,
    org_id: Optional[str] = None,
) -> tuple[List[Dict[str, Any]], int]:
    """把数据库消息投影为闭合历史，并限制历史图片数量。

    已关闭 assistant Turn 保留正文与交付事实；仅最新中断 Turn 为任务恢复
    保留完整 tool call/result 协议，不重放完成轮次的旧代码。
    """
    raw_content = row.get("content")
    role = row["role"]
    if role == "assistant" and not preserve_tool_protocol:
        params = row.get("generation_params")
        text = project_completed_assistant(
            raw_content, params.get("tool_digest") if isinstance(params, dict) else None, row=row,
        )
        messages = [{"role": "assistant", "content": text}] if text else []
        _append_image_locators(messages, row, org_id=org_id)
        return messages, 0  # Completed assistant results are represented by metadata.
    else:
        messages = extract_oai_messages_from_content(
            raw_content, role=role, ts_prefix="",
        )
    from .image_sources import content_parts
    image_parts = [
        (index, part["url"]) for index, part in enumerate(content_parts(raw_content))
        if isinstance(part, dict) and part.get("type") == "image"
        and part.get("url") and not part.get("failed")
    ][:remaining_images]
    images = [url for _, url in image_parts]
    if not images:
        _append_image_locators(messages, row, org_id=org_id)
        return messages, 0

    if role == "user":
        text_index = next(
            (
                index for index, message in enumerate(messages)
                if message.get("role") == "user"
                and isinstance(message.get("content"), str)
            ),
            None,
        )
        text_value = messages[text_index]["content"] if text_index is not None else ""
        parts: List[Dict[str, Any]] = []
        if text_value:
            parts.append({"type": "text", "text": text_value})
        parts.extend(
            {"type": "image_url", "image_url": {"url": url}}
            for url in images
        )
        user_message = {"role": "user", "content": parts}
        if text_index is None:
            messages.insert(0, user_message)
        else:
            messages[text_index] = user_message
    else:
        image_hint = "".join("\n📊 [已生成图表]" for _ in images)
        target_index = next(
            (
                index for index in range(len(messages) - 1, -1, -1)
                if messages[index].get("role") == "assistant"
                and isinstance(messages[index].get("content"), str)
            ),
            None,
        )
        if target_index is None:
            messages.append({
                "role": "assistant",
                "content": image_hint.lstrip(),
            })
        else:
            messages[target_index]["content"] += image_hint
    visible = [index for index, _ in image_parts] if role == "user" else []
    _append_image_locators(messages, row, org_id=org_id, visible_indices=visible)
    if visible and row.get('id'):
        from services.task_execution.image_visual_input import SOURCES
        user_message[SOURCES] = [{'reference': {'message_id': str(row['id']), 'content_index': index}, 'url': url}
                                 for index, url in image_parts]
    return messages, len(visible)


def _estimate_message_tokens(messages: List[Dict[str, Any]]) -> int:
    """保守估算一组标准消息的 token 数，仅用于加载日志和批次上限。"""
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            chars += sum(
                len(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        # Charge private provenance against the history budget too. It will
        # only be rendered on the authorized attempt, in compact form.
        chars += sum(len(ref) for ref in message.get('_workspace_sources', {}).get('list', []))
        chars += sum(
            len(call.get("function", {}).get("arguments", ""))
            for call in (message.get("tool_calls") or [])
        )
    return int(chars / 2.5)


def _append_tool_digest(
    messages: List[Dict[str, Any]],
    row: Dict[str, Any],
) -> None:
    """把工具摘要追加到当前 assistant 行的用户可见文本。"""
    params = row.get("generation_params") or {}
    digest = params.get("tool_digest") if isinstance(params, dict) else None
    if not isinstance(digest, dict) or not isinstance(digest.get('tools'), list):
        return

    from services.public_tool_steps import _denied
    from .history_outcomes import content_blocks
    denied = _denied(content_blocks(row.get('content')))
    represented = completed_steps(row.get("content"))
    if represented:
        # Only old summaries lack call identity. Suppress those ambiguous legacy
        # hints in the presence of explicit steps; never fold new siblings by name.
        legacy = digest.get('version') != 2
        names = {name for name, _ in represented}
        remaining = []
        for entry in digest['tools']:
            if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
                continue
            if legacy and entry['name'] in names:
                continue
            key = entry['name'], entry.get('call_id')
            if isinstance(key[1], str) and key in denied:
                continue
            if not legacy and isinstance(key[1], str) and represented[key]:
                represented[key] -= 1
                continue
            remaining.append(entry)
        digest = {**digest, "tools": remaining}

    from services.handlers.tool_digest import format_tool_digest

    annotation = format_tool_digest(digest)
    if not annotation:
        return
    target = next(
        (
            message for message in reversed(messages)
            if message.get("role") == "assistant"
            and not message.get("tool_calls")
            and isinstance(message.get("content"), (str, list))
        ),
        None,
    )
    if target is None:
        messages.append({"role": "assistant", "content": annotation.lstrip()})
        return
    if isinstance(target["content"], str):
        target["content"] += annotation
    else:
        target["content"].append({"type": "text", "text": annotation})


def _finalize_history(
    context: List[Dict[str, Any]],
    interrupt_marker: Optional[Dict[str, Any]],
    current_text: str,
    is_legacy: bool,
) -> List[Dict[str, Any]]:
    """补全工具配对、中断提示和 legacy 文本去重。"""
    context.reverse()
    context = fix_orphan_tool_calls(context)
    if interrupt_marker:
        from utils.time_context import format_relative_time

        ago_text = format_relative_time(interrupt_marker.get("interrupted_at", ""))
        context.append({
            "role": "system",
            "content": TASK_RESUMPTION_TEMPLATE.format(ago_text=ago_text),
        })
    if is_legacy and context and context[-1]["role"] == "user":
        tail_content = context[-1]["content"]
        tail = (
            extract_text_from_content(tail_content)
            if isinstance(tail_content, list) else tail_content
        )
        stripped = re.sub(r"^\[\d{2}-\d{2} \d{2}:\d{2}\] ", "", tail).strip()
        if stripped == current_text.strip():
            context.pop()
    return context


async def build_context_messages(
    db: Any,
    conversation_id: str,
    current_text: str,
    base_revision: Optional[int] = None,
    strict: bool = False,
    org_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """加载 legacy 时间线或固定 revision 的闭合历史。"""
    try:
        from core.config import settings

        budget = settings.context_history_token_budget
        max_images = settings.chat_context_max_images
        context: List[Dict[str, Any]] = []
        total_tokens = 0
        total_images = 0
        from .image_sources import content_parts
        # The query is already scoped to the authorized conversation. Client
        # image metadata cannot select an owner or filesystem root.
        owner_id, owner_scope, owner_loaded = None, "user", False
        first_assistant_seen = False
        latest_marker: Optional[Dict[str, Any]] = None
        legacy_input_removed = False

        for batch in range(5):
            query = _build_history_query(db, conversation_id, base_revision)
            query = query.order("created_at", desc=True)
            if base_revision is not None:
                query = (
                    query.order("context_revision", desc=True)
                    .order("role", desc=False)
                    .order("id", desc=True)
                )
            result = query.range(
                batch * 20, batch * 20 + 19,
            ).execute()
            rows = result.data if result else None
            if not rows:
                break
            for index, row in enumerate(rows):
                # Compare the persisted input before source locators are added.
                # Remove only the newest occurrence: repeated "继续" is history.
                if base_revision is None and batch == 0 and index == 0 and row["role"] == "user":
                    raw_text = extract_text_from_content(row.get("content"))
                    raw_text = re.sub(r"^\[\d{2}-\d{2} \d{2}:\d{2}\] ", "", raw_text).strip()
                    if raw_text == current_text.strip():
                        legacy_input_removed = True
                        continue
                if row.get("status")=="failed" and (row.get("generation_params") or {}).get("origin")!="chat_image":
                    continue
                parts = content_parts(row.get("content"))
                if any(isinstance(part, dict) and part.get("type") == "image" for part in parts):
                    if not owner_loaded:
                        conversation = db.table("conversations").select("user_id,scope_type").eq("id", conversation_id).maybe_single().execute().data
                        owner_id = conversation.get("user_id") if isinstance(conversation, dict) else None
                        owner_scope = conversation.get("scope_type", "user") if isinstance(conversation, dict) else "user"
                        owner_loaded = True
                    if owner_id:
                        from .image_sources import discovered_image_sources
                        row["_trusted_image_sources"] = discovered_image_sources(
                            row, db, org_id=org_id, owner_id=owner_id, scope=owner_scope)
                preserve_tool_protocol = False
                if (row["role"] == "assistant" and parts and not first_assistant_seen
                        and (row.get("generation_params") or {}).get("origin") != "chat_image"):
                    first_assistant_seen = True
                    latest_marker = extract_interrupt_marker(row.get("content"))
                    preserve_tool_protocol = latest_marker is not None
                messages, image_count = _row_to_oai_messages(
                    row,
                    max(0, max_images - total_images),
                    preserve_tool_protocol=preserve_tool_protocol,
                    org_id=org_id,
                )
                if row["role"] == "assistant":
                    _append_tool_digest(messages, row)
                    if (not preserve_tool_protocol and messages
                            and row.get("status") == "completed" and messages[0].get("role") == "assistant"):
                        from services.agent.file_listing_archive import retain_listing
                        retain_listing(messages[0], parts)
                if not messages:
                    continue
                context.extend(messages)
                total_images += image_count
                total_tokens += _estimate_message_tokens(messages)
            if len(rows) < 20 or total_tokens >= budget:
                break

        context = _finalize_history(
            context, latest_marker, current_text, base_revision is None and not legacy_input_removed,
        )
        if context:
            logger.debug(
                f"Context injected | conversation_id={conversation_id} | "
                f"count={len(context)} | tokens={total_tokens} | "
                f"budget={budget} | images={total_images}"
            )
        return context
    except Exception as error:
        logger.warning(
            f"Context injection failed, skipping | "
            f"conversation_id={conversation_id} | "
            f"base_revision={base_revision} | error={error}"
        )
        if strict:
            raise
        return []
