"""
后台任务轮询服务

运行模式由环境变量自动决定：
- 有 CALLBACK_BASE_URL → 兜底模式（默认 120s）
- 无 CALLBACK_BASE_URL → 主轮询模式（默认 15s）
- 可通过 POLL_INTERVAL_SECONDS 手动覆盖

统一调用 TaskCompletionService 处理完成/失败。
通用媒体超时保留原单查证，不能仅凭本地时钟判定供应商拒绝。
"""

from core.database_guard import require_database_ready
import asyncio
from contextlib import suppress
import random
from datetime import datetime, timezone

from loguru import logger


from core.config import Settings, get_settings
from core.task_config import IMAGE_TASK_TIMEOUT_MINUTES, VIDEO_TASK_TIMEOUT_MINUTES
from services.adapters import (
    create_image_adapter,
    create_video_adapter,
)
from services.adapters.base import (
    ImageGenerateResult,
    TaskStatus,
)
from services.task_completion_service import TaskCompletionService

# 默认轮询间隔（秒）
_DEFAULT_POLL_INTERVAL_WITH_WEBHOOK = 120  # 有回调时：兜底模式
_DEFAULT_POLL_INTERVAL_NO_WEBHOOK = 15     # 无回调时：主轮询模式


def pollable(task: dict) -> bool:
    from services.kie_image_fallback_service import fallback_needs_review
    from services.kie_image_fallback_request import request_params

    external = task.get("external_task_id")
    if (not isinstance(external, str) or not external.strip() or external != external.strip()
            or external in {"unknown", str(task.get("id")), str(task.get("client_task_id"))}
            or fallback_needs_review(task)):
        return False
    try:
        params = request_params(task)
    except (TypeError, ValueError):
        return False
    lifecycle = params.get("_media_lifecycle_v1")
    return not params.get("_media_request_v1") or (
        isinstance(lifecycle, dict) and lifecycle.get("phase") in ("accepted", "uncertain")
    )


def _resolve_poll_interval(settings: Settings) -> int:
    """根据配置自动选择轮询间隔"""
    if settings.poll_interval_seconds > 0:
        return settings.poll_interval_seconds
    if settings.callback_base_url:
        return _DEFAULT_POLL_INTERVAL_WITH_WEBHOOK
    return _DEFAULT_POLL_INTERVAL_NO_WEBHOOK


class BackgroundTaskWorker:
    """后台任务轮询器（自适应模式，带执行锁防止重叠）"""

    def __init__(self, db):
        self.db = db
        self.settings: Settings = get_settings()
        self.poll_interval = _resolve_poll_interval(self.settings)
        self.is_running = False
        self._poll_lock = asyncio.Lock()
        self._last_consistency_check = None  # 上次数据一致性检查时间
        self._last_scoring_aggregation = None  # 上次模型评分聚合时间
        self._last_wecom_dup_check = None     # 上次企微重复账号检查时间（每天）

        # 定时任务扫描器（嵌入主循环）
        # 设计文档: docs/document/TECH_定时任务心跳系统.md §4.2
        from services.scheduler.scanner import ScheduledTaskScanner
        self._scheduled_scanner = ScheduledTaskScanner(db)
        from services.social_ops.worker import SocialOpsWorker
        self._social_ops = SocialOpsWorker(db)
        from services.handlers.chat_image_lifecycle import ChatImageLifecycle
        self._chat_images = ChatImageLifecycle(db, self.settings)
        from services.handlers.native_video_queue import NativeVideoQueue
        self._native_videos=NativeVideoQueue(db,self.settings)
        self._native_video_loop_task=None
        self._chat_image_loop_task = None
        self._detail_page_loop_task = None
        self._social_publish_loop_task = None
        from services.detail_page_generation import DetailPageWorker
        self._detail_pages = DetailPageWorker(db)

    def bind_desktop_images(self, queue):
        self._chat_images.desktop_queue = queue

    async def _chat_image_loop(self):
        await self._recovery_loop(self._chat_images, 'Chat image')

    async def _native_video_loop(self):
        await self._recovery_loop(self._native_videos,'Native video')

    async def _detail_page_loop(self):
        await self._recovery_loop(self._detail_pages, 'Detail page')

    async def _recovery_loop(self, service, label):
        """Independent discovery loops; one subsystem cannot stall the other."""
        last_error = None
        while self.is_running:
            require_database_ready()
            try:
                await service.scan()
                last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Compatible reader-first rollout may precede migrations.
                kind = type(error).__name__
                if kind != last_error:
                    logger.warning("{} recovery unavailable | error_type={}", label, kind)
                last_error = kind
            await asyncio.sleep(2)

    async def _social_publish_loop(self):
        """Bounded schedule maintenance independent of the 120s fallback poll."""
        last_error = None
        while self.is_running:
            require_database_ready()
            try:
                await self._social_ops.poll_publish()
                last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                kind = type(error).__name__
                if kind != last_error:
                    logger.warning("Social publish recovery unavailable | error_type={}", kind)
                last_error = kind
            await asyncio.sleep(15)

    async def _get_active_org_ids(self) -> list[str]:
        """获取所有活跃企业的 org_id 列表（用于后台任务按 org 迭代）"""
        try:
            result = (
                self.db.table("organizations")
                .select("id")
                .eq("status", "active")
                .execute()
            )
            return [str(row["id"]) for row in (result.data or [])]
        except Exception as e:
            logger.warning(f"Failed to load active orgs | error={e}")
            return []

    async def start(self):
        """启动后台工作器"""
        self.is_running = True
        self._chat_image_loop_task = asyncio.create_task(self._chat_image_loop(), name="chat-image-recovery")
        self._native_video_loop_task=asyncio.create_task(self._native_video_loop(),name='native-video-recovery')
        self._detail_page_loop_task = asyncio.create_task(self._detail_page_loop(), name="detail-page-recovery")
        self._social_publish_loop_task = asyncio.create_task(self._social_publish_loop(), name="social-publish-scan")
        mode = "fallback" if self.settings.callback_base_url else "primary"
        logger.info(
            f"BackgroundTaskWorker started | mode={mode} | "
            f"interval={self.poll_interval}s | "
            f"callback={'configured' if self.settings.callback_base_url else 'none'}"
        )

        while self.is_running:
            require_database_ready()
            try:
                if self._poll_lock.locked():
                    logger.warning("Previous polling not finished, skipping this round")
                    await asyncio.sleep(self.poll_interval)
                    continue

                async with self._poll_lock:
                    await self.poll_pending_tasks()
                    await self.cleanup_stale_tasks()
                    await self._scheduled_scanner.poll()  # 定时任务扫描
                    await self._social_ops.poll()
                    await self.check_data_consistency()
                    await self.check_wecom_duplicates()

            except Exception as e:
                logger.error(f"BackgroundTaskWorker error: {e}", exc_info=True)

            await asyncio.sleep(self.poll_interval)

    async def stop(self):
        """停止后台工作器"""
        self.is_running = False
        if self._social_publish_loop_task is not None:
            self._social_publish_loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._social_publish_loop_task
            self._social_publish_loop_task = None
        await self._social_ops.stop()
        loops = [job for job in (self._chat_image_loop_task, self._detail_page_loop_task,self._native_video_loop_task) if job is not None]
        for job in loops:
            job.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        self._chat_image_loop_task = self._detail_page_loop_task = self._native_video_loop_task = None
        await asyncio.gather(self._chat_images.close(), self._detail_pages.close(),self._native_videos.close())
        logger.info("BackgroundTaskWorker stopped")

    def _pending_pages(self, *, media_only=False):
        """Keyset pages keep memory bounded even as settlement removes rows."""
        after = None
        size = 128
        columns = ("id,type,model_id,external_task_id,client_task_id,request_params,"
                   "user_id,org_id,version")
        if not media_only:
            columns += (",status,started_at,delivery_context,conversation_id,error_message,"
                        "credit_transaction_id,accumulated_content,accumulated_blocks,"
                        "placeholder_message_id")
        total = 0
        while True:
            try:
                query = self.db.table("tasks").select(
                    columns, count="exact" if media_only and after is None else None
                ).in_("status", ["pending", "running"])
                if media_only:
                    query = query.in_("type", ["image", "video"])
                if after is not None:
                    query = query.gt("id", after)
                page = query.order("id").limit(size).execute()
            except Exception as error:
                logger.warning("pending_page_failed | media={} error_type={}", media_only, type(error).__name__)
                return
            if not page or not page.data:
                return
            if media_only and after is None:
                total = page.count if isinstance(page.count, int) else len(page.data)
            after = page.data[-1].get("id")
            yield page.data, total
            if len(page.data) < size:
                return

    async def poll_pending_tasks(self):
        """Bound both loaded rows and waiting coroutines. Keep the existing 60s spread."""
        limit = max(1, int(getattr(self.settings, 'kie_qps_limit', 50)))
        loop = asyncio.get_running_loop()
        start = loop.time()
        offset = 0

        async def process(task, due):
            await asyncio.sleep(max(0, due - loop.time()))
            try:
                require_database_ready()
                await self.query_and_process(task)
            except Exception as error:
                logger.error("poll_failed | error_type={}", type(error).__name__)

        for page, total in self._pending_pages(media_only=True):
            candidates = [task for task in page if pollable(task)]
            random.shuffle(candidates)
            for base in range(0, len(candidates), limit):
                batch = candidates[base:base + limit]
                await asyncio.gather(*(process(task, start + (offset + i) * 60 / max(1, total))
                                       for i, task in enumerate(batch)))
                offset += len(batch)
        if offset:
            logger.info("Polled {} tasks (fallback)", offset)

    async def query_and_process(self, task: dict):
        """
        查询 Provider 任务状态，完成/失败时交给统一处理服务

        熔断时仅复核已绑定的 KIE 原单，等待正常轮询重新确认后再结算。
        """
        from services.adapters.types import ModelProvider, ProviderUnavailableError
        from services.circuit_breaker import is_provider_available
        from services.kie_image_fallback_service import needs_fallback_resume

        if not pollable(task):
            return
        require_database_ready()
        external_task_id = task["external_task_id"]
        task_type = task["type"]
        model_id = task.get("model_id")
        if task_type not in ("image", "video"):
            return

        # 续接等待可能产生新提交，不能使用只读查单资格。
        if needs_fallback_resume(task):
            if not is_provider_available(ModelProvider.KIE):
                return
            await TaskCompletionService(self.db).process_result(
                external_task_id,
                ImageGenerateResult(task_id=external_task_id, status=TaskStatus.FAILED,
                                    fail_code="400", fail_msg="Image fetch failed"),
            )
            return

        # 🔥 DEBUG: 记录开始查询
        logger.info(
            f"[POLL] Querying task | task_id={external_task_id} | "
            f"type={task_type} | model={model_id}"
        )

        try:
            factory = create_image_adapter if task_type == "image" else create_video_adapter
            adapter = factory(model_id)
        except ProviderUnavailableError as exc:
            if exc.provider != ModelProvider.KIE or not task.get("id"):
                return
            # 轮询快照可能已过时。熔断时仅观察仍绑定的原单，结果不进入补发或结算。
            from services.adapters.media_query import query_bound_media

            current = TaskCompletionService(self.db).get_task(external_task_id)
            binding = ("id", "org_id", "user_id", "type", "model_id", "external_task_id", "version")
            if (
                not current or current.get("status") not in ("pending", "running")
                or any(current.get(k) != task.get(k) for k in binding)
                or not pollable(current) or needs_fallback_resume(current)
            ):
                return
            try:
                observed = await query_bound_media(current)
            except Exception as error:
                logger.warning(f"[POLL] Original order unavailable | error={type(error).__name__}")
                return
            require_database_ready()
            logger.info(f"[POLL] Original order observed | local_task_id={task['id']} | state={observed}")
            self.db.table("tasks").update({
                "last_polled_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", task["id"]).eq("external_task_id", external_task_id).execute()
            return
        except Exception as error:
            logger.error(f"[POLL] Provider adapter unavailable | error={type(error).__name__}")
            return

        try:
            try:
                require_database_ready()
                query_result = await adapter.query_task(external_task_id)
                if query_result.task_id != external_task_id:
                    raise ValueError("Unconfirmed media receipt")

                # 🔥 DEBUG: 记录查询结果
                logger.info(
                    f"[POLL] Query result | task_id={external_task_id} | "
                    f"status={query_result.status.value} | "
                    f"has_urls={'Yes' if (hasattr(query_result, 'image_urls') and query_result.image_urls) or (hasattr(query_result, 'video_url') and query_result.video_url) else 'No'}"
                )
            finally:
                await adapter.close()

        except Exception as e:
            require_database_ready()
            logger.error(
                f"[POLL] Provider query failed | task_id={external_task_id} | "
                f"model={model_id} | error={e}",
                exc_info=True
            )
            self.db.table("tasks").update({
                "last_polled_at": datetime.now(timezone.utc).isoformat(),
            }).eq("external_task_id", external_task_id).execute()
            return

        require_database_ready()
        # 更新 last_polled_at 用于监控
        self.db.table("tasks").update({
            "last_polled_at": datetime.now(timezone.utc).isoformat(),
        }).eq("external_task_id", external_task_id).execute()

        # 完成/失败 → 交给统一处理服务（包含幂等检查）
        if query_result.status in (TaskStatus.SUCCESS, TaskStatus.FAILED):
            print(f"🔥🔥🔥 POLL: Task ready | {external_task_id} | {query_result.status.value}", flush=True)
            logger.info(
                f"[POLL] Task ready for processing | task_id={external_task_id} | "
                f"status={query_result.status.value}"
            )

            if not is_provider_available(adapter.provider):
                return
            service = TaskCompletionService(self.db)
            print(f"🔥🔥🔥 POLL: Calling process_result | {external_task_id}", flush=True)
            await service.process_result(external_task_id, query_result)
            print(f"🔥🔥🔥 POLL: process_result done | {external_task_id}", flush=True)

            logger.info(
                f"Task processed via fallback | task_id={external_task_id} | "
                f"status={query_result.status.value}"
            )
        else:
            # 🔥 DEBUG: 记录非终态任务
            logger.info(
                f"[POLL] Task not ready | task_id={external_task_id} | "
                f"status={query_result.status.value} | skipping"
            )

    async def cleanup_stale_tasks(self):
        """清理超时任务（包括 chat 类型）"""
        now = datetime.now(timezone.utc)

        cleaned_count = 0

        for task in (row for page, _ in self._pending_pages() for row in page):
            from services.handlers.chat_image_lifecycle import is_chat_image
            from services.handlers.native_video_queue import is_native_video
            if is_chat_image(task) or is_native_video(task):
                continue
            from services.conversation_task import is_actor_task
            if is_actor_task(task):
                continue
            # 跳过没有 started_at 的任务（可能是旧数据或创建时未设置）
            if not task.get("started_at"):
                continue

            started_at = datetime.fromisoformat(
                task["started_at"].replace("Z", "+00:00")
            )

            task_type = task["type"]
            if task_type == "chat":
                max_duration_minutes = 10
            elif task_type == "image":
                max_duration_minutes = IMAGE_TASK_TIMEOUT_MINUTES
            else:
                max_duration_minutes = VIDEO_TASK_TIMEOUT_MINUTES

            if (now - started_at).total_seconds() > max_duration_minutes * 60:
                await self._handle_timeout(task, max_duration_minutes)
                if task_type not in ("image", "video"):
                    cleaned_count += 1

        if cleaned_count > 0:
            logger.info(f"Cleaned {cleaned_count} stale tasks")

    async def _handle_timeout(self, task: dict, max_duration_minutes: int):
        """The elapsed local deadline is not a terminal provider receipt."""
        external_task_id = task.get("external_task_id")
        task_type = task["type"]
        error_msg = f"任务超时 (超过{max_duration_minutes}分钟)"
        if task_type in ("image", "video"):
            # Bound tasks continue through the regular poller/webhook. An
            # interrupted bind must not release money or allow another create.
            # Never overwrite an existing provider or manual review reason.
            if pollable(task):
                logger.warning("MEDIA_RECONCILIATION_PENDING | local_task_id={} | lookup=original",
                               task.get("id"))
                return
            logger.warning("MEDIA_RECONCILIATION_PENDING | local_task_id={} | lookup=manual",
                           task.get("id"))
            if (not task.get("id") or task.get("version") is None
                    or task.get("error_message") is not None):
                return
            try:
                require_database_ready()
                query = (self.db.table("tasks")
                         .update({"error_message": "供应商受理情况待核对，请勿重复提交"})
                         .eq("id", task["id"]).eq("version", task["version"])
                         .in_("status", ["pending", "running"]).is_("error_message", "null"))
                if external_task_id is None:
                    query = query.is_("external_task_id", "null")
                else:
                    query = query.eq("external_task_id", external_task_id)
                query.execute()
            except Exception as exc:
                logger.error("MEDIA_REVIEW_NOTICE_FAILED | local_task_id={} | error={}",
                             task["id"], type(exc).__name__)
            return

        # Only non-media tasks retain the prior local timeout handling.
        # 注：_refund_credits 检查 status="pending"，不会重复退回
        try:
            transaction_id = task.get("credit_transaction_id")
            if transaction_id:
                await self._refund_credits(transaction_id)

            # Chat 超时：将已生成的部分内容回写到 messages 表（避免用户丢失内容）
            accumulated = (task.get("accumulated_content") or "").strip()
            message_id = task.get("placeholder_message_id")
            if accumulated and message_id:
                from services.task_utils import save_accumulated_to_message
                client_task_id = task.get("client_task_id") or external_task_id
                saved = save_accumulated_to_message(
                    self.db,
                    message_id=message_id,
                    conversation_id=task["conversation_id"],
                    accumulated_content=accumulated,
                    model_id=task.get("model_id", "unknown"),
                    client_task_id=client_task_id,
                    task_type=task_type,
                    accumulated_blocks=task.get("accumulated_blocks"),
                    # chat 超时：任务真的失败了，状态应该 failed（之前硬编码 completed 是 bug）
                    status="failed",
                )
                if saved:
                    logger.info(
                        f"Chat timeout: saved accumulated_content to messages | "
                        f"task_id={external_task_id} | content_len={len(accumulated)}"
                    )

            self.db.table("tasks").update({
                "status": "failed",
                "error_message": error_msg,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", task["id"]).execute()

            logger.warning(
                f"Task timeout (direct) | id={task['id']} | "
                f"external_id={external_task_id} | "
                f"type={task_type} | refunded={bool(transaction_id)}"
            )
        except Exception as e:
            logger.error(
                f"Timeout direct fallback failed | id={task['id']} | "
                f"task_id={external_task_id} | error={e}"
            )

        # 释放任务限制槽位（无论上方成功与否都要释放）
        await self._release_task_slot(task)

    async def _release_task_slot(self, task: dict) -> None:
        """从 task 的 request_params 提取 slot_id 并释放"""
        from services.task_limit_service import release_task_slot
        await release_task_slot(task)

    async def _refund_credits(self, transaction_id: str) -> None:
        """
        退回积分（原子操作：CAS检查+退回余额+更新状态在单个SQL事务内完成）

        chat 任务超时时调用；image/video 超时走 TaskCompletionService → handler.on_error()
        """
        try:
            result = self.db.rpc(
                'atomic_refund_credits',
                {'p_transaction_id': transaction_id}
            ).execute()

            data = result.data
            if data and data.get('refunded'):
                logger.info(
                    f"Credits refunded | transaction_id={transaction_id} | "
                    f"user_id={data.get('user_id')} | amount={data.get('amount')}"
                )
            else:
                reason = data.get('reason', 'unknown') if data else 'no_response'
                logger.warning(f"Refund skipped | tx={transaction_id} | reason={reason}")
        except Exception as e:
            logger.error(f"Refund failed | transaction_id={transaction_id} | error={e}")

    async def check_data_consistency(self):
        """
        定期检查数据一致性（每小时运行一次）

        检查以下异常并发送告警（不自动修复）：
        - completed 消息但没有 URL
        - pending 消息但有 URL
        - 超过24小时的 pending 消息
        """
        from datetime import datetime, timezone
        from services.data_consistency_checker import DataConsistencyChecker

        now = datetime.now(timezone.utc)

        # 检查是否需要运行（每小时一次）
        if self._last_consistency_check is not None:
            elapsed = (now - self._last_consistency_check).total_seconds()
            if elapsed < 3600:  # 1小时 = 3600秒
                return

        try:
            from core.org_scoped_db import OrgScopedDB

            # 按企业迭代 + 散客（多租户隔离）
            all_results = {"total_checked": 0, "total_issues": 0}
            for oid in [*await self._get_active_org_ids(), None]:
                scoped_db = OrgScopedDB(self.db, oid)
                checker = DataConsistencyChecker(scoped_db)
                results = await checker.check_and_alert()
                all_results["total_checked"] += results.get("total_checked", 0)
                all_results["total_issues"] += results.get("total_issues", 0)
            results = all_results

            self._last_consistency_check = now

            # 记录检查结果
            # 详细日志已在 checker._send_alert() 中记录
            # 这里只记录简要信息
            if results["total_issues"] == 0:
                logger.debug("Data consistency check completed | no issues found")

        except Exception as e:
            logger.error(f"Data consistency check failed | error={e}", exc_info=True)

    async def check_wecom_duplicates(self):
        """每天检查企微重复账号（孤儿用户 + 同名重复）

        commit cd12ed7 之后，DB 唯一约束 + 原子 RPC + 应用层走 RPC 三层防御
        理论上不会再出现新增重复。本检查作为兜底监控，发现异常立即上报 Sentry。
        """
        from datetime import datetime, timezone
        from services.wecom_dup_monitor import WecomDuplicateMonitor

        now = datetime.now(timezone.utc)

        # 每 24 小时一次
        if self._last_wecom_dup_check is not None:
            elapsed = (now - self._last_wecom_dup_check).total_seconds()
            if elapsed < 86400:
                return

        try:
            monitor = WecomDuplicateMonitor(self.db)
            await monitor.check_and_alert()
            self._last_wecom_dup_check = now
        except Exception as e:
            logger.error(f"Wecom dup check failed | error={e}", exc_info=True)

    async def _run_model_scoring(self):
        """每小时执行模型评分聚合"""
        from core.config import get_settings
        from services.knowledge_workspace import retirement
        if retirement.RETIRED or not get_settings().kb_legacy_scoring_enabled:
            return
        now = datetime.now(timezone.utc)
        if self._last_scoring_aggregation is not None:
            elapsed = (now - self._last_scoring_aggregation).total_seconds()
            if elapsed < 3600:
                return

        try:
            from services.model_scorer import aggregate_model_scores

            # 按企业迭代 + 散客（多租户隔离）
            for oid in await self._get_active_org_ids():
                await aggregate_model_scores(org_id=oid)
            await aggregate_model_scores(org_id=None)
        except Exception as e:
            logger.error(f"Model scoring aggregation failed | error={e}")
        finally:
            self._last_scoring_aggregation = now
