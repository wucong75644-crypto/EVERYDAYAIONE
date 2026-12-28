"""Conversation Actor 企微 Outbox 的通道发送适配器。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from loguru import logger
from services.message_utils import parse_content
from services.org.config_resolver import AsyncOrgConfigResolver
from services.wecom.markdown_adapter import (
    adapt_for_app,
    clean_for_stream,
    split_long_message,
)
from services.wecom.stream_keepalive import (
    KEEPALIVE_TIMEOUT,
    stop_stream_keepalive,
)


@dataclass(frozen=True)
class WecomDeliveryItem:
    key: str
    kind: str
    content: str
    source_call_id: str | None = None


class WecomDeliverySender:
    """把持久消息展开为稳定分项，并按智能机器人/自建应用发送。"""

    def __init__(
        self,
        db: Any,
        ws_client_getter: Callable[[str | None], Any],
    ) -> None:
        self._resolver = AsyncOrgConfigResolver(db)
        self._ws_client_getter = ws_client_getter

    def build_items(
        self,
        task: Mapping[str, Any],
        message: Mapping[str, Any] | None,
        context: Mapping[str, Any],
        *,
        delivery_kind: str = "assistant_terminal",
    ) -> list[WecomDeliveryItem]:
        if delivery_kind == "web_user_message":
            text = "\n\n".join(
                str(part["text"])
                for part in parse_content((message or {}).get("content"))
                if part.get("type") == "text" and part.get("text")
            )
            if not text:
                return []
            return self._text_items(
                "web-user:text", f"来自 Web：\n{text}", context,
            )
        if task.get("status") == "failed":
            text = str(task.get("error_message") or "生成失败，请稍后重试。")
            key = "stream:text" if context.get("stream_id") else "error:0"
            return self._text_items(key, text, context)

        items: list[WecomDeliveryItem] = []
        parts = parse_content((message or {}).get("content"))
        text_parts = [
            str(part["text"])
            for part in parts
            if part.get("type") == "text" and part.get("text")
        ]
        graphic_fallbacks = [
            fallback
            for part in parts
            if (fallback := _structured_fallback(part)) is not None
        ]
        stream_text = "\n\n".join([*text_parts, *graphic_fallbacks])
        files = {}
        for index, part in enumerate(parts):
            if (part.get("type") == "tool_step" and part.get("status") == "completed"
                    and delivery_kind == "assistant_terminal" and task.get("status") == "completed"
                    and context.get("transport") == "app" and context.get("chattype") == "single"):
                descriptors = part.get("result_files")
                call = part.get("tool_call_id")
                if (isinstance(descriptors, list) and len(descriptors) == 1
                        and isinstance(descriptors[0], dict) and isinstance(call, str) and call):
                    ref = descriptors[0].get("ref")
                    if isinstance(ref, str) and ref.startswith("mcp-file-"):
                        from hashlib import sha256
                        key = "file:" + sha256(ref.encode()).hexdigest()
                        files.setdefault(key, WecomDeliveryItem(key, "file", ref, call))
                continue
            kind = part.get("type")
            if kind in {"chart", "diagram", "table"}:
                logger.info(
                    "wecom_structured_fallback | "
                    f"task_id={task.get('id')} | content_index={index} | "
                    f"content_type={kind} | renderer="
                    f"{part.get('spec_format') or part.get('format') or 'unknown'}"
                )
                if not context.get("stream_id"):
                    fallback = _structured_fallback(part)
                    if fallback:
                        items.extend(
                            self._text_items(
                                f"{kind}:{index}", fallback, context,
                            )
                        )
                continue
            value = part.get("text") if kind == "text" else part.get("url")
            if kind not in {"text", "image", "video"} or not value:
                continue
            if kind == "text":
                if context.get("stream_id"):
                    continue
                items.extend(
                    self._text_items(f"text:{index}", str(value), context)
                )
            else:
                items.append(WecomDeliveryItem(f"{kind}:{index}", kind, str(value)))
        items.extend(files.values())
        # A shared stream request cannot attest its final frame. Keep that
        # checkpoint last even after expiry so recovery sees the same plan.
        if context.get("stream_id") and (stream_text or items):
            items.append(WecomDeliveryItem(
                "stream:text", "text", stream_text or "本条回复包含媒体，详见单独消息。",
            ))
        if not items:
            items.extend(
                self._text_items(
                    "empty:0", "抱歉，AI 没有生成回复内容。", context,
                )
            )
        return items

    @staticmethod
    def _text_items(
        key: str,
        text: str,
        context: Mapping[str, Any],
    ) -> list[WecomDeliveryItem]:
        if context.get("transport") != "app":
            return [WecomDeliveryItem(key, "text", text)]
        adapted, msgtype = adapt_for_app(text)
        return [
            WecomDeliveryItem(f"{key}:{index}", msgtype, chunk)
            for index, chunk in enumerate(
                split_long_message(adapted, max_bytes=2000)
            )
        ]

    async def send(
        self,
        context: Mapping[str, Any],
        item: WecomDeliveryItem,
    ) -> bool:
        if item.kind == "file":
            return False
        transport = context.get("transport")
        if transport == "smart_robot":
            return await self._send_smart_robot(context, item)
        if transport == "app":
            return await self._send_app(context, item)
        raise RuntimeError("WECOM_DELIVERY_TRANSPORT_INVALID")

    async def send_receipt(
        self, context: Mapping[str, Any], item: WecomDeliveryItem, *, load_file=None,
    ) -> str:
        """Durable callers must never infer delivery from a legacy boolean."""
        try:
            if item.kind == "file" and (
                context.get("transport") != "app" or context.get("chattype") != "single"
                or not item.source_call_id or not callable(load_file)
            ):
                return "rejected"
            if context.get("transport") == "smart_robot":
                result = await self._send_smart_robot(context, item, receipt=True)
            elif context.get("transport") == "app":
                result = await self._send_app(context, item, receipt=True, load_file=load_file)
            else:
                return "rejected"
        except Exception:
            return "unknown"
        return result if result in ("accepted", "rejected", "retryable") else "unknown"

    async def _send_smart_robot(
        self,
        context: Mapping[str, Any],
        item: WecomDeliveryItem,
        *, receipt: bool = False,
    ) -> bool | str:
        client = self._ws_client_getter(_optional_str(context.get("org_id")))
        chatid = _required_str(context, "chatid")
        if not client or not client.is_connected:
            return "retryable" if receipt else False
        if receipt and (not client.org_id or client.org_id != context.get("org_id")):
            return "rejected"
        if item.kind == "text" and context.get("stream_task_id"):
            task_id = str(context["stream_task_id"])
            await stop_stream_keepalive(task_id)
            if _stream_is_current(context):
                await client.send_stream_chunk(
                    req_id=_required_str(context, "stream_req_id"),
                    stream_id=_required_str(context, "stream_id"),
                    content=clean_for_stream(item.content),
                    finish=True,
                )
                # The stream shares its req_id with prior chunks and keepalives.
                return "unknown" if receipt else bool(client.is_connected)
        msgtype = "markdown" if item.kind in {"text", "image"} else "text"
        content = item.content
        if item.kind == "text":
            content = clean_for_stream(content)
        elif item.kind == "image":
            content = f"![图片]({content})"
        else:
            content = f"视频已生成：{content}"
        if receipt:
            return await client.send_proactive_receipt(chatid, msgtype, {"content": content})
        sent = await client.send_proactive(
            chatid=chatid,
            msgtype=msgtype,
            content={"content": content},
        )
        return bool(sent and client.is_connected)

    async def _send_app(
        self,
        context: Mapping[str, Any],
        item: WecomDeliveryItem,
        *, receipt: bool = False, load_file=None,
    ) -> bool | str:
        from services.wecom.app_message_sender import (
            OrgWecomCreds,
            send_image,
            send_markdown,
            send_text,
            send_video,
            upload_temp_media,
        )

        org_id = _required_str(context, "org_id")
        agent_id = await self._resolver.get(org_id, "wecom_agent_id")
        secret = await self._resolver.get(org_id, "wecom_agent_secret")
        if not agent_id or not secret:
            if receipt:
                return "rejected"
            raise RuntimeError("WECOM_APP_CREDENTIALS_MISSING")
        creds = OrgWecomCreds(
            org_id=org_id,
            corp_id=_required_str(context, "corp_id"),
            agent_id=int(agent_id),
            agent_secret=secret,
        )
        userid = _required_str(context, "wecom_userid")
        if receipt and ("|" in userid or userid.strip().lower() == "@all" or not userid.strip()
                        or item.kind not in {"text", "markdown", "image", "video", "file"}):
            return "rejected"
        if item.kind == "file":
            from services.wecom.app_message_sender import send_result_file
            return await send_result_file(userid, creds, load_file) if receipt else False
        if item.kind in {"text", "markdown"}:
            if item.kind == "markdown":
                return await send_markdown(userid, item.content, creds, receipt=receipt)
            return await send_text(userid, item.content, creds, receipt=receipt)
        media_id = await upload_temp_media(item.content, creds, item.kind)
        if not media_id:
            return await send_text(
                userid,
                f"{'图片' if item.kind == 'image' else '视频'}已生成：{item.content}",
                creds, receipt=receipt,
            )
        if item.kind == "image":
            return await send_image(userid, media_id, creds, receipt=receipt)
        return await send_video(userid, media_id, creds, receipt=receipt)


def _required_str(context: Mapping[str, Any], key: str) -> str:
    value = context.get(key)
    if not value:
        raise RuntimeError(f"WECOM_DELIVERY_CONTEXT_MISSING:{key}")
    return str(value)


def _optional_str(value: Any) -> str | None:
    return str(value) if value else None


def _graphic_fallback(part: Mapping[str, Any]) -> str | None:
    kind = part.get("type")
    title = str(part.get("title") or "").strip()
    if kind == "diagram":
        source = part.get("source")
        if not isinstance(source, str) or not source.strip():
            return None
        heading = f"关系图：{title}" if title else "关系图（Mermaid 源码）"
        return f"{heading}\n\n```text\n{source}\n```"
    if kind != "chart":
        return None
    option = part.get("option")
    if not isinstance(option, Mapping):
        return None
    heading = f"数据图表：{title}" if title else "数据图表（原始数据）"
    formatted = json.dumps(option, ensure_ascii=False, indent=2)
    return f"{heading}\n\n```json\n{formatted}\n```"


def _structured_fallback(part: Mapping[str, Any]) -> str | None:
    """把已持久化的结构化内容块降级为企微可发送的 Markdown。"""
    if part.get("type") != "table":
        return _graphic_fallback(part)
    columns = part.get("columns")
    rows = part.get("rows")
    if not isinstance(columns, list) or not columns or not isinstance(rows, list):
        return None
    columns = [str(column) for column in columns]
    lines = [
        f"### {part.get('title')}" if part.get("title") else "### 数据表格",
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows[:200]:
        if not isinstance(row, Mapping):
            continue
        values = [str(row.get(column, "")).replace("|", "\\|") for column in columns]
        lines.append("| " + " | ".join(values) + " |")
    return "\n".join(lines)


def _stream_is_current(context: Mapping[str, Any]) -> bool:
    required = ("stream_task_id", "stream_req_id", "stream_id")
    if any(not context.get(key) for key in required):
        return False
    started_at = context.get("stream_started_at")
    return isinstance(started_at, (int, float)) and (
        0 <= time.time() - started_at < KEEPALIVE_TIMEOUT
    )
