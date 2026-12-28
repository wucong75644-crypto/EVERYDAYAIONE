"""Conversation Actor 的 WebSocket 进度与 fencing 持久化 Sink。"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

from loguru import logger
from psycopg.types.json import Jsonb

from schemas.websocket import (
    build_content_block_add,
    build_message_chunk,
    build_message_start,
    build_stream_end,
    build_thinking_chunk,
)
from services.public_tool_steps import public_blocks, public_step
from services.tools.resource_access import public_receipt
from services.conversation_delivery_store import (
    ConversationDeliveryStore,
    DeliverySession,
)
from services.agent.observability.chat_stream import ChatStreamDiagnostics


_PERSIST_EVERY_CHUNKS = 20
_DELIVERY_RETRY_ATTEMPTS = 3
_DELIVERY_RETRY_BASE_SECONDS = 0.05


def _merge_tool_step(blocks, update):
    """Mirror mergeToolStep for Actor snapshots and accepted stream events."""
    def facts(step):
        return step.get("business_facts") or {}

    call_id, name = update.get("tool_call_id"), update.get("tool_name")
    matches = [i for i, step in enumerate(blocks) if step.get("type") == "tool_step"
               and call_id and name and step.get("tool_call_id") == call_id
               and step.get("tool_name") == name]
    if matches and facts(update).get("restricted"):
        # Restriction covers every earlier receipt of this invocation.
        blocks[matches[0]] = update
        for index in reversed(matches[1:]):
            del blocks[index]
        return True
    if any(facts(blocks[i]).get("restricted") for i in matches):
        return False

    source = facts(update).get("source_ref")
    exact = [i for i in matches if facts(blocks[i]).get("source_ref") == source]
    if len(exact) > 1:
        return False
    if not exact and len(matches) == 1:
        previous = blocks[matches[0]]
        if previous.get("status") == "running" and not facts(previous).get("source_ref"):
            exact = matches
    status = update.get("status")
    if not exact:
        if matches and not source and status == "running":
            return False
        blocks.append(update)
        return True

    index = exact[0]
    previous = blocks[index]
    if status == "running" and (previous.get("status") != "running"
            or not previous.get("execution_status") and update.get("execution_status") == "not_started"):
        return False
    if status not in ("running", "completed", "error", "cancelled") and previous.get("status") not in (
        "running", "unknown",
    ):
        return False
    blocks[index] = update
    return True


@dataclass(frozen=True)
class ActorDelivery:
    task_id: str
    push_task_id: str
    execution_token: str
    conversation_id: str
    message_id: str
    user_id: str
    org_id: str | None
    model_id: str
    execution_attempt: int = 1


class ActorWebSink:
    """实时推送 Actor 过程事件，并以 fencing token 保存恢复进度。"""

    def __init__(
        self,
        db: Any,
        delivery: ActorDelivery,
        cancellation_event: asyncio.Event,
        websocket: Any,
        delivery_store: ConversationDeliveryStore | None = None,
    ) -> None:
        self._db = db
        self._delivery = delivery
        self._cancellation_event = cancellation_event
        self._websocket = websocket
        self._delivery_store = delivery_store
        self._session: DeliverySession | None = None
        self._text = ""
        self._thinking = ""
        self._blocks: list[dict[str, Any]] = []
        self._content_offsets: dict[str, int] = {}
        self._chunks_since_persist = 0
        self._diagnostics = ChatStreamDiagnostics()
        self._body_events = 0

    async def start(self) -> None:
        await self._ensure_session()
        delivery_seq = await self._append_event(
            "message_start", {"model": self._delivery.model_id},
        )
        await self._send(
            build_message_start(
                task_id=self._delivery.push_task_id,
                conversation_id=self._delivery.conversation_id,
                message_id=self._delivery.message_id,
                model=self._delivery.model_id,
                delivery_session_id=self._session.session_id if self._session else None,
                stream_id=self._session.stream_id if self._session else None,
                execution_attempt=(
                    self._session.execution_attempt if self._session else None
                ),
                delivery_seq=delivery_seq,
            )
        )

    async def on_text(self, text: str, *, content_delivery_id=None, content_offset=None, from_reply=False) -> None:
        from services.agent.observability.chat_lifecycle import chat_phase
        self._body_events += 1
        if self._body_events == 1:
            chat_phase('sink.first_body', task_id=self._delivery.task_id, attempt=self._delivery.execution_attempt)
        self._diagnostics.on_text(len(text))
        if content_delivery_id is None:
            self._text += text
        elif from_reply:
            from .content_stream import append_reply
            self._text = append_reply(self._blocks, text, content_delivery_id, self._text, self._content_offsets)
        payload = {"chunk": text}
        if content_delivery_id is not None:
            payload.update(content_delivery_id=content_delivery_id, content_offset=content_offset)
        self._chunks_since_persist += 1
        delivery_seq = await self._append_event(
            "message_chunk", payload,
        )
        if self._body_events == 1 and delivery_seq is not None:
            chat_phase('sink.first_persisted', task_id=self._delivery.task_id, attempt=self._delivery.execution_attempt)
        await self._send(
            build_message_chunk(
                task_id=self._delivery.push_task_id,
                conversation_id=self._delivery.conversation_id,
                message_id=self._delivery.message_id,
                chunk=text,
                content_delivery_id=content_delivery_id, content_offset=content_offset,
                delivery_session_id=self._session.session_id if self._session else None,
                stream_id=self._session.stream_id if self._session else None,
                execution_attempt=(
                    self._session.execution_attempt if self._session else None
                ),
                delivery_seq=delivery_seq,
            )
        )
        if self._body_events == 1:
            chat_phase('sink.first_push', task_id=self._delivery.task_id, attempt=self._delivery.execution_attempt)
        if self._chunks_since_persist >= _PERSIST_EVERY_CHUNKS:
            await self._persist()

    async def on_thinking(self, text: str) -> None:
        self._thinking += text
        delivery_seq = await self._append_event(
            "thinking_chunk", {"chunk": text},
        )
        await self._send(
            build_thinking_chunk(
                task_id=self._delivery.push_task_id,
                conversation_id=self._delivery.conversation_id,
                message_id=self._delivery.message_id,
                chunk=text,
                accumulated=self._thinking,
                delivery_session_id=self._session.session_id if self._session else None,
                stream_id=self._session.stream_id if self._session else None,
                execution_attempt=(
                    self._session.execution_attempt if self._session else None
                ),
                delivery_seq=delivery_seq,
            )
        )

    async def on_block(self, block: dict[str, Any]) -> None:
        block = public_step(block)
        if block.get("type") == "tool_step":
            if not _merge_tool_step(self._blocks, block):
                return
        else:
            replacement = block.get('content_replaces_text')
            text_index = next((i for i in range(len(self._blocks) - 1, -1, -1)
                               if self._blocks[i].get('type') == 'text'), None)
            if (not block.get('content_delivery_id') and block.get('content_artifact_id') and replacement and text_index is not None
                    and not self._blocks[text_index].get('content_artifact_id')
                    and self._blocks[text_index].get('text') == replacement
                    and block['text'].startswith(replacement + '\n\n')):
                self._blocks.pop(text_index)
            if block.get('content_artifact_id') and not block.get('content_delivery_id'):
                if replacement and self._text.endswith(replacement):
                    self._text = self._text[:-len(replacement)] + block['text']
                elif not self._text.endswith(block['text']):
                    self._text += block['text']
            from .content_stream import upsert
            updated = upsert(self._blocks, block, self._text, self._content_offsets)
            if updated is not None:
                self._text = updated
            else:
                self._blocks.append(block)
            if block.get('type') == 'content_text_delta':
                await self.on_text(block['chunk'], content_delivery_id=block['content_delivery_id'],
                                   content_offset=block['content_offset'])
                return
        delivery_seq = await self._append_event(
            "content_block_add", {"block": block},
        )
        await self._send(
            build_content_block_add(
                task_id=self._delivery.push_task_id,
                conversation_id=self._delivery.conversation_id,
                message_id=self._delivery.message_id,
                block=block,
                delivery_session_id=self._session.session_id if self._session else None,
                stream_id=self._session.stream_id if self._session else None,
                execution_attempt=(
                    self._session.execution_attempt if self._session else None
                ),
                delivery_seq=delivery_seq,
            )
        )
        await self._persist()

    async def on_block_update(self, block: dict[str, Any]) -> None:
        """更新已投递的结构化 block，并通过同一交付会话持久化。"""
        # Completed Actor calls have already passed project_workspace_receipts.
        await self.on_block(public_receipt(block))

    async def on_tool_calls(
        self, _tool_calls: list[dict[str, Any]], _turn: int,
    ) -> None:
        """工具调用由 running tool_step 事件投影，避免新增 outbox 事件类型。"""
        return None

    async def on_tool_result(self, **_kwargs: Any) -> None:
        """工具结果由 tool_step 更新投影，保持交付事件类型向后兼容。"""
        return None

    async def flush(self) -> None:
        await self.flush_progress()
        delivery_seq = await self._append_event("stream_end", {})
        await self._send(
            build_stream_end(
                task_id=self._delivery.push_task_id,
                conversation_id=self._delivery.conversation_id,
                message_id=self._delivery.message_id,
                delivery_session_id=self._session.session_id if self._session else None,
                stream_id=self._session.stream_id if self._session else None,
                execution_attempt=(
                    self._session.execution_attempt if self._session else None
                ),
                delivery_seq=delivery_seq,
            )
        )

    async def flush_progress(self) -> None:
        """在安全点前刷入最新进度，不发送 stream_end。

        暂停/取消会据此快照物化 messages；这里不能把写失败降级为日志，
        否则 PostgreSQL 会确认暂停但遗漏最后一段用户可见内容。
        """
        await self._persist(required=True)

    def seed_progress(
        self,
        accumulated_content: str | None,
        accumulated_blocks: list[dict[str, Any]] | None,
    ) -> None:
        """RESUME 时把 checkpoint 前已确认的 delivery 进度带入新 attempt。"""
        self._text = accumulated_content or ""
        self._content_offsets.clear()
        self._blocks = []
        for block in public_blocks([
            public_receipt(block) for block in (accumulated_blocks or [])
            if isinstance(block, dict) and not block.get("internal_image_repair")
        ]):
            if block.get("type") == "tool_step":
                _merge_tool_step(self._blocks, block)
            else:
                self._blocks.append(block)

    async def _persist(self, *, required: bool = False) -> None:
        with self._diagnostics.measure("persist"):
            await self._persist_progress(required=required)

    async def _persist_progress(self, *, required: bool = False) -> None:
        self._chunks_since_persist = 0
        attempts = 3 if required else 1
        for attempt in range(1, attempts + 1):
            try:
                with self._diagnostics.measure("progress"):
                    response = await self._db.rpc(
                        "update_generation_progress",
                        {
                            "p_task_id": self._delivery.task_id,
                            "p_execution_token": self._delivery.execution_token,
                            "p_accumulated_content": self._text,
                            "p_accumulated_blocks": Jsonb(self._blocks),
                        },
                    ).execute()
                result = response.data if response else None
                if not isinstance(result, dict):
                    raise RuntimeError("ACTOR_PROGRESS_RESULT_INVALID")
                if result.get("outcome") in {
                    "ownership_lost",
                    "lease_expired",
                    "terminal",
                }:
                    self._cancellation_event.set()
                    raise asyncio.CancelledError
                if self._delivery_store is not None and self._session is not None:
                    with self._diagnostics.measure("snapshot"):
                        snapshot = await self._delivery_store.save_snapshot(
                            task_id=self._delivery.task_id,
                            execution_token=self._delivery.execution_token,
                            content=self._text,
                            blocks=self._blocks,
                        )
                    if snapshot.get("outcome") == "ownership_lost":
                        self._cancellation_event.set()
                        raise asyncio.CancelledError
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if "OWNERSHIP_LOST" in str(error):
                    self._cancellation_event.set()
                    raise asyncio.CancelledError from error
                if attempt < attempts:
                    await asyncio.sleep(0.05 * attempt)
                    continue
                logger.warning(
                    "actor_progress_write_failed | "
                    f"task_id={self._delivery.task_id} | "
                    f"error={type(error).__name__} | required={required}"
                )
                if required:
                    raise RuntimeError("ACTOR_PROGRESS_PERSIST_REQUIRED") from error

    async def _ensure_session(self) -> None:
        if self._delivery_store is None or self._session is not None:
            return
        try:
            self._session = await self._delivery_store.begin(
                task_id=self._delivery.task_id,
                execution_token=self._delivery.execution_token,
                execution_attempt=self._delivery.execution_attempt,
                message_id=self._delivery.message_id,
            )
        except RuntimeError as error:
            if "OWNERSHIP_LOST" in str(error):
                self._cancellation_event.set()
                raise asyncio.CancelledError from error
            raise

    async def _append_event(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> int | None:
        with self._diagnostics.measure("append"):
            return await self._append_delivery_event(event_type, payload)

    async def _append_delivery_event(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> int | None:
        if self._delivery_store is None:
            return None
        await self._ensure_session()
        if self._session is None:
            return None
        event_id = str(uuid.uuid4())
        last_error: Exception | None = None
        for attempt in range(_DELIVERY_RETRY_ATTEMPTS):
            try:
                result = await self._delivery_store.append(
                    task_id=self._delivery.task_id,
                    execution_token=self._delivery.execution_token,
                    event_type=event_type,
                    payload=payload,
                    event_id=event_id,
                )
                if result.get("outcome") != "appended":
                    raise RuntimeError(
                        "DELIVERY_EVENT_APPEND_"
                        + str(result.get("outcome", "invalid")).upper()
                    )
                return int(result["delivery_seq"])
            except RuntimeError as error:
                if any(
                    marker in str(error)
                    for marker in ("OWNERSHIP_LOST", "LEASE_EXPIRED", "TERMINAL")
                ):
                    self._cancellation_event.set()
                    raise asyncio.CancelledError from error
                last_error = error
            except Exception as error:
                last_error = error
            if attempt + 1 < _DELIVERY_RETRY_ATTEMPTS:
                await asyncio.sleep(_DELIVERY_RETRY_BASE_SECONDS * (2**attempt))

        logger.error(
            "actor_delivery_event_append_failed | "
            f"task_id={self._delivery.task_id} | event={event_type} | "
            f"event_id={event_id} | attempts={_DELIVERY_RETRY_ATTEMPTS} | "
            f"error={type(last_error).__name__ if last_error else 'unknown'}"
        )
        raise RuntimeError("DELIVERY_EVENT_PERSISTENCE_FAILED") from last_error

    async def _send(self, message: dict[str, Any]) -> None:
        with self._diagnostics.measure("send"):
            await self._send_message(message)

    async def _send_message(self, message: dict[str, Any]) -> None:
        try:
            await self._websocket.send_to_task_or_user(
                self._delivery.push_task_id,
                self._delivery.user_id,
                message,
                org_id=self._delivery.org_id,
            )
        except Exception as error:
            logger.warning(
                "actor_progress_delivery_failed | "
                f"task_id={self._delivery.task_id} | "
                f"message_type={message.get('type')} | "
                f"error={type(error).__name__}"
            )

    def finish_diagnostics(self, outcome: str) -> None:
        from services.agent.observability.chat_lifecycle import chat_phase
        chat_phase('generation.end', task_id=self._delivery.task_id, attempt=self._delivery.execution_attempt)
        self._diagnostics.finish(
            outcome=outcome,
            task_id=self._delivery.task_id,
            execution_attempt=(
                self._session.execution_attempt if self._session else self._delivery.execution_attempt
            ),
            stream_id=self._session.stream_id if self._session else None,
        )
