"""定时任务企微结果的持久化 Outbox 投递 Worker。"""

from __future__ import annotations

from core.database_guard import require_database_ready
import asyncio
import re
from dataclasses import dataclass
from typing import Any, Mapping

from loguru import logger

from services.wecom.delivery_evidence import (
    EvidenceStopped, RetryableSend, deliver_items, scheduled_version,
)
from services.wecom.delivery_scope import scheduled_scope, scheduled_video_scope, scheduled_web_scope
from services.wecom.delivery_sender import WecomDeliveryItem, WecomDeliverySender


_OWNERSHIP_LOST = {"ownership_lost", "lease_expired"}


@dataclass(frozen=True)
class ScheduledTaskDeliveryClaim:
    delivery_id: str
    run_id: str
    delivery_kind: str
    lease_token: str
    org_id: str
    target_context: Mapping[str, Any]
    payload: Mapping[str, Any]

    @classmethod
    def from_result(cls, result: Mapping[str, Any]) -> "ScheduledTaskDeliveryClaim":
        required = ("delivery_id", "run_id", "lease_token", "org_id")
        if result.get("outcome") != "claimed" or any(
            not result.get(key) for key in required
        ):
            raise RuntimeError("SCHEDULED_TASK_DELIVERY_CLAIM_INVALID")
        target = result.get("target_context")
        payload = result.get("payload")
        kind = str(result.get("delivery_kind") or "")
        if (
            not isinstance(target, Mapping)
            or not isinstance(payload, Mapping)
            or kind not in {"result", "owner_alert"}
            or target.get("type") not in {"wecom_user", "wecom_group", "web"}
            or (target.get("type") == "web" and not (target.get("user_id") and target.get("conversation_id")))
            or (target.get("type") != "web" and (
                not target.get("chatid") or not isinstance(result.get("delivery_evidence"), dict)
            ))
        ):
            raise RuntimeError("SCHEDULED_TASK_DELIVERY_CLAIM_INVALID")
        return cls(
            delivery_id=str(result["delivery_id"]),
            run_id=str(result["run_id"]),
            delivery_kind=kind,
            lease_token=str(result["lease_token"]),
            org_id=str(result["org_id"]),
            target_context=target,
            payload=payload,
        )


class ScheduledTaskDeliveryWorker:
    """从数据库租约领取定时企微投递，确保 WS 断线后仍会重试。"""

    def __init__(
        self,
        db: Any,
        sender: WecomDeliverySender,
        *,
        poll_interval_seconds: float = 2,
        lease_seconds: int = 120,
        max_attempts: int = 8,
        send_timeout_seconds: float = 30,
    ) -> None:
        if (
            poll_interval_seconds <= 0
            or not 15 <= lease_seconds <= 300
            or send_timeout_seconds <= 0
            or send_timeout_seconds >= lease_seconds
        ):
            raise ValueError("invalid scheduled delivery worker timing")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self._db = db
        self._sender = sender
        self._poll_interval = poll_interval_seconds
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._send_timeout = send_timeout_seconds
        self._running = False
        self._wake_event = asyncio.Event()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        logger.info("ScheduledTaskDeliveryWorker started")
        try:
            while self._running:
                processed = await self._run_safely()
                if processed:
                    continue
                await self._wait_for_next_poll()
        finally:
            logger.info("ScheduledTaskDeliveryWorker stopped")

    async def stop(self) -> None:
        self._running = False
        self._wake_event.set()

    async def run_once(self) -> bool:
        require_database_ready()
        result = await self._rpc(
            "claim_scheduled_task_delivery",
            {
                "p_lease_seconds": self._lease_seconds,
                "p_max_attempts": self._max_attempts,
            },
        )
        if result.get("outcome") == "empty":
            return False
        await self._process(ScheduledTaskDeliveryClaim.from_result(result))
        return True

    async def _run_safely(self) -> bool:
        try:
            return await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(
                "scheduled_task_delivery_scan_failed | "
                f"error={type(error).__name__}"
            )
            return False

    async def _wait_for_next_poll(self) -> None:
        self._wake_event.clear()
        try:
            await asyncio.wait_for(
                self._wake_event.wait(), timeout=self._poll_interval,
            )
        except asyncio.TimeoutError:
            pass

    async def _process(self, claim: ScheduledTaskDeliveryClaim) -> None:
        check_error = None
        try:
            if claim.target_context.get("type") == "web":
                await self._deliver_web(claim)
                await self._complete(claim)
                return
            context = {
                "org_id": claim.org_id,
                "transport": "smart_robot",
                "chatid": str(claim.target_context["chatid"]),
            }
            content = claim.payload.get("content")
            if isinstance(content, list) and content:
                items = self._sender.build_items(
                    {"id": claim.run_id, "status": "completed"},
                    {"content": content},
                    context,
                    delivery_kind=claim.delivery_kind,
                )
            else:
                text = _format_payload(claim.payload)
                if not text.strip():
                    raise ValueError("EMPTY_DELIVERY")
                items = [WecomDeliveryItem(
                    key=f"scheduled:{claim.delivery_id}",
                    kind="text",
                    content=text,
                )]

            async def send(item):
                nonlocal check_error
                if item.kind in {"video", "text"}:
                    try:
                        async with asyncio.timeout(self._send_timeout):
                            await self._verify_videos(claim, item)
                    except PermissionError:
                        return "rejected"
                    except Exception as exc:
                        check_error = exc
                        logger.warning("scheduled_video_check_unavailable | error={}", type(exc).__name__)
                        return "retryable"
                # No new task or intervening await after final authorization.
                # Only failures after this point carry uncertain send effects.
                async with asyncio.timeout(self._send_timeout):
                    return await self._sender.send_receipt(context, item)

            await deliver_items(
                self._rpc, "scheduled", claim,
                scheduled_version(claim.run_id, claim.delivery_kind, claim.payload),
                items, lambda: scheduled_scope(self._db, claim),
                send, set(),
            )
            await self._complete(claim)
        except RetryableSend as exc:
            await self._fail(claim, check_error or exc)
        except EvidenceStopped:
            logger.warning("scheduled_delivery_stopped | delivery_id={}", claim.delivery_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._fail(claim, error)

    async def _verify_videos(self, claim, item):
        parts = _referenced_videos(claim.payload, item)
        if not parts:
            return
        from oss2.exceptions import NoSuchKey
        from services.assets.asset_identity import is_allowed_asset_url
        from services.handlers.native_video_storage import verify
        from services.oss_service import get_oss_service

        if claim.delivery_kind != "result":
            raise PermissionError
        for part in parts:
            url = part["url"]
            # Native storage issues fixed URLs only. A temporary address or
            # missing proof may be retried within the existing attempt limit.
            if not is_allowed_asset_url(url):
                raise PermissionError
            if ("?" in url or "#" in url
                    or not isinstance(part.get("asset_id"), str)
                    or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", part["asset_id"])
                    or not isinstance(part.get("content_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", part["content_sha256"])):
                raise VideoProofUnavailable

        videos = await scheduled_video_scope(self._db, claim, item, parts)
        try:
            oss = get_oss_service()
            for task, output in videos:
                try:
                    require_database_ready()
                    await verify(oss, task, output)
                except (NoSuchKey, ValueError) as exc:
                    raise InvalidVideoObject from exc
        except InvalidVideoObject as exc:
            raise PermissionError from exc
        except Exception as exc:
            raise VideoProofUnavailable from exc
        if videos != await scheduled_video_scope(self._db, claim, item, parts):
            raise PermissionError

    async def _deliver_web(self, claim):
        # Atomic, idempotent message insertion: a crash before lease completion
        # retries the same delivery ID without creating a second chat message.
        result = await scheduled_web_scope(self._db, claim, save=True)
        if result.get("outcome") not in {"saved", "existing"}:
            raise RuntimeError("SCHEDULED_WEB_DELIVERY_" + str(result.get("outcome")))
        from services.websocket_manager import ws_manager
        target = claim.target_context
        try:
            await scheduled_web_scope(self._db, claim)
            await ws_manager.send_to_user(str(target["user_id"]), {
                "type": "conversation_updated", "conversation_id": target["conversation_id"],
            }, org_id=claim.org_id)
            if result["outcome"] == "saved":
                await scheduled_web_scope(self._db, claim)
                await ws_manager.send_to_user(str(target["user_id"]), {
                    "type": "scheduled_task_result", "data": {
                        "run_id": claim.run_id, "message_id": result["message_id"],
                        "conversation_id": target["conversation_id"],
                        "task_name": claim.payload.get("task_name"),
                    },
                }, org_id=claim.org_id)
        except Exception as error:
            logger.warning("scheduled_web_online_hint_failed | error={}", type(error).__name__)

    async def _complete(self, claim: ScheduledTaskDeliveryClaim) -> None:
        result = await self._rpc(
            "complete_scheduled_task_delivery",
            {
                "p_delivery_id": claim.delivery_id,
                "p_lease_token": claim.lease_token,
            },
        )
        if result.get("outcome") in {"delivered", "already_delivered"}:
            return
        if result.get("outcome") in _OWNERSHIP_LOST:
            logger.warning(
                "scheduled_task_delivery_ownership_lost | "
                f"delivery_id={claim.delivery_id}"
            )
            return
        raise RuntimeError("SCHEDULED_TASK_DELIVERY_COMPLETE_INVALID")

    async def _fail(
        self, claim: ScheduledTaskDeliveryClaim, error: Exception,
    ) -> None:
        try:
            result = await self._rpc(
                "fail_scheduled_task_delivery",
                {
                    "p_delivery_id": claim.delivery_id,
                    "p_lease_token": claim.lease_token,
                    "p_error": "WECOM_WS_UNAVAILABLE" if isinstance(error, RetryableSend) else type(error).__name__,
                    "p_max_attempts": self._max_attempts,
                },
            )
        except Exception as fail_error:
            logger.error(
                "scheduled_task_delivery_fail_recording_failed | "
                f"delivery_id={claim.delivery_id} | "
                f"error={type(fail_error).__name__}"
            )
            return
        outcome = result.get("outcome")
        if outcome in _OWNERSHIP_LOST:
            logger.warning(
                "scheduled_task_delivery_ownership_lost | "
                f"delivery_id={claim.delivery_id}"
            )
            return
        level = logger.critical if outcome == "dead" else logger.warning
        level(
            "scheduled_task_delivery_failed | "
            f"delivery_id={claim.delivery_id} | run_id={claim.run_id} | "
            f"org_id={claim.org_id} | outcome={outcome} | "
            f"error={type(error).__name__}"
        )

    async def _rpc(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await self._db.rpc(name, params).execute()
        if not response or not isinstance(response.data, dict):
            raise RuntimeError(f"SCHEDULED_TASK_DELIVERY_RPC_INVALID:{name}")
        return response.data


class VideoProofUnavailable(Exception):
    """No dispatch. The existing outbox retry limit applies."""


class InvalidVideoObject(Exception):
    """A trusted object lookup contradicted the registered output."""


def _video_attachment(file):
    for field in ("kind", "type", "mime_type", "mime", "content_type"):
        value = str(file.get(field) or "").strip().lower()
        if value == "video" or value.startswith("video/"):
            return True
    return any(re.search(r"\.(?:mp4|m4v|mov|webm|avi|mkv|mpeg|mpg|wmv|flv|3gp)$",
                         str(file.get(k) or "").strip(), re.I)
               for k in ("name", "filename", "file_name"))


def _referenced_videos(payload, item):
    """Bind only structured references included in this reserved item."""
    parts = payload.get("content")
    if item.kind == "video":
        key = re.fullmatch(r"video:(0|[1-9][0-9]*)", item.key)
        if not key or not isinstance(parts, list) or int(key[1]) >= len(parts):
            raise PermissionError
        part = parts[int(key[1])]
        if (not isinstance(part, dict) or part.get("type") != "video"
                or part.get("url") != item.content):
            raise PermissionError
        return [part]
    refs = []
    for entries, legacy in ((parts, False), (payload.get("files"), True)):
        if not isinstance(entries, list):
            continue
        for part in entries:
            if not isinstance(part, dict):
                continue
            url = part.get("url")
            if not isinstance(url, str) or not url or url not in item.content:
                continue
            if (_video_attachment(part) if legacy else part.get("type") == "video"):
                refs.append(part)
    return refs


def _format_payload(payload: Mapping[str, Any]) -> str:
    text = str(payload.get("text") or "")
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        return text
    lines = [text, "", "📎 **附件：**"]
    for file in files:
        if not isinstance(file, Mapping) or not file.get("url"):
            continue
        lines.append(
            f"- [{file.get('name', '附件')}]({file.get('url', '')})"
        )
    return "\n".join(lines) if len(lines) > 3 else text
