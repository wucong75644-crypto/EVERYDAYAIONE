"""KIE 图片获取失败的独立单次重试；不负责结算或前端结果持久化。"""

import asyncio
import os
import time
from datetime import datetime, timezone
from enum import Enum

from loguru import logger

from core.database_guard import require_database_ready
from core.task_config import IMAGE_TASK_TIMEOUT_MINUTES
from services.adapters.base import ImageGenerateResult, TaskStatus
from services.adapters.kie.client import KieAPIError
from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
from services.adapters.kie.shadow_upload_store import get_overseas_shadow_upload
from services.adapters.types import ModelProvider, ProviderUnavailableError
from services.circuit_breaker import is_provider_available
from services.kie_image_fallback_request import (
    legacy_generate_kwargs, replay_request, request_params, safe_error,
)

STATE_KEY = "_kie_image_fetch_fallback"
ATTEMPTED_KEY = "_kie_image_fetch_fallback_attempted"
FROM_KEY = "_kie_image_fetch_fallback_from_task_id"
WAIT_SECONDS = 60
SUBMIT_SECONDS = 60
_waiters: dict[tuple[str, str], asyncio.Task] = {}


class FallbackOutcome(Enum):
    NOT_APPLICABLE = "not_applicable"
    PROCESSING = "processing"
    FINAL_FAILURE = "final_failure"


def is_kie_image(task: dict) -> bool:
    return task.get("type") == "image" and task.get("model_id") in IMAGE_MODEL_CONFIGS


def fallback_state(task: dict) -> dict:
    state = request_params(task).get(STATE_KEY, {})
    return state if isinstance(state, dict) else {}


def _valid_receipt(task, params, order, original):
    from services.handlers.media_dispatch import valid_new_order

    return order != original and valid_new_order(task, order, params)


def fallback_needs_review(task: dict) -> bool:
    """原单回执无法证明一次已越过派发边界的旁路请求是否受理。"""
    if task.get("type") != "image":
        return False
    try:
        params = request_params(task)
    except (TypeError, ValueError):
        return True
    if STATE_KEY not in params:
        # 旧记录只有 attempted 时，已经切到新外单的仍可正常结算。
        return bool(params.get(ATTEMPTED_KEY) and (
            not params.get(FROM_KEY)
            or not _valid_receipt(task, params, task.get("external_task_id"), params[FROM_KEY])
        ))
    state = params[STATE_KEY]
    if not isinstance(state, dict) or not state.get("original_task_id"):
        return True
    if params.get(FROM_KEY, state["original_task_id"]) != state["original_task_id"]:
        return True
    phase = state.get("phase")
    if phase == "submitted":
        return (not state.get("retry_task_id")
                or state["retry_task_id"] != task.get("external_task_id")
                or not _valid_receipt(task, params, state["retry_task_id"], state["original_task_id"]))
    if state["original_task_id"] != task.get("external_task_id") or state.get("retry_task_id"):
        return True
    if phase == "waiting":
        return bool(params.get(ATTEMPTED_KEY))
    if phase == "failed":
        # 旧版本也会把响应丢失、绑定异常和重启时的 submitting 写成 failed。
        return state.get("reason") not in (
            "prepare", "shadow_upload_failed", "shadow_upload_wait_timeout", "provider_rejected",
        )
    return True


def needs_fallback_resume(task: dict) -> bool:
    return is_kie_image(task) and fallback_state(task).get("phase") == "waiting"


def preserve_fallback_on_restart(task: dict) -> bool:
    """专用重试仍走原完成/结算入口，不能由启动时流式孤儿清理抢先退款。"""
    if not is_kie_image(task) or not task.get("external_task_id"):
        return False
    params = request_params(task)
    return bool(params.get(STATE_KEY) or params.get(ATTEMPTED_KEY))


def defer_stale_timeout(task: dict) -> bool:
    """必须在完成处理锁内使用最新记录；上传等待有自己的截止时间。"""
    if not is_kie_image(task) or needs_fallback_resume(task):
        return False
    started = task.get("started_at")
    if not started:
        return False
    elapsed = time.time() - datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
    return elapsed < IMAGE_TASK_TIMEOUT_MINUTES * 60


class KieImageFallbackService:
    def __init__(self, db):
        self.db = db

    def _get_task(self, local_id: str) -> dict | None:
        return self.db.table("tasks").select("*").eq("id", local_id).maybe_single().execute().data

    def _save_state(self, task: dict, state: dict, **fields) -> bool:
        params = {**request_params(task), STATE_KEY: state, FROM_KEY: state["original_task_id"]}
        if state["phase"] != "waiting":
            params[ATTEMPTED_KEY] = True
        version = task.get("version", 1)
        update = {"request_params": params, "version": version + 1, **fields}
        result = (
            self.db.table("tasks").update(update).eq("id", task["id"])
            .eq("external_task_id", task["external_task_id"]).eq("version", version)
            .in_("status", ["pending", "running"]).execute()
        )
        if not result.data:
            return False
        task.update(update)
        return True

    async def handle_failure(self, task: dict, result: ImageGenerateResult) -> FallbackOutcome:
        if not is_kie_image(task):
            return FallbackOutcome.NOT_APPLICABLE
        params = request_params(task)
        known = bool(params.get(STATE_KEY) or params.get(ATTEMPTED_KEY))
        enabled = os.getenv("KIE_IMAGE_FETCH_FALLBACK_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
        if not known and (not enabled or str(result.fail_code or "") != "400"):
            return FallbackOutcome.NOT_APPLICABLE

        current = self._get_task(task["id"])
        if not current or current["status"] not in {"pending", "running"}:
            return FallbackOutcome.PROCESSING
        if current["external_task_id"] != task["external_task_id"]:
            return FallbackOutcome.PROCESSING
        task = current
        state = fallback_state(task)
        if fallback_needs_review(task):
            return FallbackOutcome.PROCESSING
        if state.get("phase") in {"submitted", "failed"}:
            return FallbackOutcome.FINAL_FAILURE
        if not state and request_params(task).get(ATTEMPTED_KEY):
            return FallbackOutcome.FINAL_FAILURE  # 兼容上一版已经发出的重试。
        if not state:
            state = {
                "phase": "waiting", "original_task_id": task["external_task_id"],
                "wait_deadline": time.time() + WAIT_SECONDS,
                "original_started_at": task.get("started_at"),
            }
            if not self._save_state(task, state, started_at=self._now(), status="pending"):
                return FallbackOutcome.PROCESSING
            self._log(task, "WAITING")
        return await self._wait_or_submit(task, state)

    async def _wait_or_submit(self, task: dict, state: dict) -> FallbackOutcome:
        cache = await get_overseas_shadow_upload(state["original_task_id"])
        if not is_provider_available(ModelProvider.KIE):
            return FallbackOutcome.PROCESSING
        if cache and cache["status"] == "failed":
            return self._fail(task, state, "shadow_upload_failed")
        # 上传在窗口内完成，即使恢复轮询较晚仍可使用；旧缓存没有时间则只在窗口内使用。
        ready_in_time = cache and cache["status"] == "ready" and cache.get("updated_at", time.time()) <= state["wait_deadline"]
        if not ready_in_time:
            if time.time() >= state["wait_deadline"]:
                return self._fail(task, state, "shadow_upload_wait_timeout")
            self._schedule_wait(task, state["wait_deadline"])
            return FallbackOutcome.PROCESSING
        return await self._submit(task, state, cache)

    async def _submit(self, task: dict, state: dict, cache: dict) -> FallbackOutcome:
        from services.adapters.factory import create_image_adapter
        from services.handlers.base import BaseHandler

        adapter = None
        try:
            adapter = create_image_adapter(task["model_id"])
            callback = BaseHandler._build_callback_url(None, adapter.provider.value)
            prepared = replay_request(task, cache, callback)
            kwargs = legacy_generate_kwargs(task, cache, adapter, callback) if prepared is None else None
        except ProviderUnavailableError:
            if adapter:
                await self._close_adapter(adapter, task)
            return FallbackOutcome.PROCESSING
        except Exception as exc:
            if adapter:
                await self._close_adapter(adapter, task)
            return self._fail(task, state, "prepare", exc)

        try:
            require_database_ready()
            if not is_provider_available(ModelProvider.KIE):
                return FallbackOutcome.PROCESSING
            state = {**state, "phase": "submitting"}
            if not self._save_state(task, state):
                return FallbackOutcome.PROCESSING
            self._log(task, "SUBMITTING")
            try:
                require_database_ready()
                if not is_provider_available(ModelProvider.KIE):
                    return self._review(task, state, "admission_changed")
                async with asyncio.timeout(SUBMIT_SECONDS):
                    if prepared is not None:
                        response = await adapter.submit_prepared_fallback(prepared)
                    else:
                        response = await adapter.generate(**kwargs)
                retry_task_id = response.task_id
                if not _valid_receipt(task, request_params(task), retry_task_id, state["original_task_id"]):
                    raise ValueError("Missing or ambiguous fallback receipt")
            except Exception as exc:
                # KIE 异常码可能取自响应体，不能单凭它证明 HTTP 层明确拒绝。
                if isinstance(exc, KieAPIError) and getattr(exc, "definitive_rejection", False) is True:
                    return self._fail(task, state, "provider_rejected")
                return self._review(task, state, "submission_unconfirmed", exc)
            self._log(task, "ACCEPTED", retry_task_id=retry_task_id)
            receipt = {**state, "retry_task_id": retry_task_id}
            try:
                bound = self._save_state(
                    task, {**receipt, "phase": "submitted"},
                    external_task_id=retry_task_id, status="pending", started_at=self._now(),
                    error_message=None, completed_at=None,
                )
            except Exception as exc:
                return self._review(task, receipt, "bind", exc)
            if not bound:
                return self._review(task, receipt, "bind")
            self._log(task, "SUBMITTED", retry_task_id=retry_task_id)
            return FallbackOutcome.PROCESSING
        finally:
            await self._close_adapter(adapter, task)

    def _review(self, task: dict, state: dict, reason: str, exc: Exception | None = None) -> FallbackOutcome:
        self._log(task, "BIND_FAILED" if reason == "bind" else "UNCERTAIN",
                  retry_task_id=state.get("retry_task_id"), manual_review=True,
                  error_type=type(exc).__name__ if exc else "", reason=reason)
        # 只允许改写同一版 submitting。绑定已提交但回包丢失时，CAS 不会覆盖新单。
        # 数据库不可用时原提交标记仍阻断旧单结算、二次派单和超时退款。
        try:
            saved = self._save_state(task, {**state, "phase": "uncertain", "reason": reason})
        except Exception:
            saved = False
        if not saved:
            self._log(task, "REVIEW_NOT_CONFIRMED", retry_task_id=state.get("retry_task_id"),
                      manual_review=True)
        return FallbackOutcome.PROCESSING

    def _fail(self, task: dict, state: dict, reason: str, exc: Exception | None = None) -> FallbackOutcome:
        self._log(task, "FAILED", reason=reason, error_type=type(exc).__name__ if exc else "", error=safe_error(exc) if exc else "")
        if not self._save_state(task, {**state, "phase": "failed", "reason": reason}):
            return FallbackOutcome.PROCESSING
        return FallbackOutcome.FINAL_FAILURE

    def _schedule_wait(self, task: dict, deadline: float) -> None:
        key = (task["id"], fallback_state(task)["original_task_id"])
        running = _waiters.get(key)
        if running and not running.done():
            return
        _waiters[key] = asyncio.create_task(
            self._wait_for_upload(key, deadline), name=f"kie-image-fallback:{key[0]}",
        )

    async def _wait_for_upload(self, key: tuple[str, str], deadline: float) -> None:
        """仅等待旁路缓存；就绪或到期后通知原完成入口一次，不做故障恢复循环。"""
        from services.task_completion_service import TaskCompletionService

        try:
            while time.time() < deadline:
                await asyncio.sleep(min(1, max(0, deadline - time.time())))
                cache = await get_overseas_shadow_upload(key[1])
                if cache and cache["status"] != "pending":
                    break
            result = ImageGenerateResult(task_id=key[1], status=TaskStatus.FAILED, fail_code="400", fail_msg="Image fetch failed")
            await TaskCompletionService(self.db).process_result(key[1], result)
        except Exception as exc:
            logger.warning("KIE_IMAGE_FETCH_FALLBACK_WAIT_FAILED | local_task_id={} | error_type={}", key[0], type(exc).__name__)
        finally:
            if _waiters.get(key) is asyncio.current_task():
                _waiters.pop(key, None)

    @staticmethod
    async def _close_adapter(adapter, task: dict) -> None:
        try:
            await adapter.close()
        except Exception as exc:
            logger.warning("KIE_IMAGE_FETCH_FALLBACK_CLOSE_FAILED | local_task_id={} | error_type={}", task["id"], type(exc).__name__)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _log(task: dict, event: str, **details) -> None:
        state = fallback_state(task)
        started = state.get("wait_deadline", time.time() + WAIT_SECONDS) - WAIT_SECONDS
        logger.info(
            "KIE_IMAGE_FETCH_FALLBACK_{} | local_task_id={} | original_task_id={} | "
            "retry_task_id={} | phase={} | duration_ms={} | details={}",
            event, task["id"], state.get("original_task_id", task["external_task_id"]),
            details.pop("retry_task_id", state.get("retry_task_id", "")), state.get("phase", ""),
            max(0, int((time.time() - started) * 1000)), details,
        )
