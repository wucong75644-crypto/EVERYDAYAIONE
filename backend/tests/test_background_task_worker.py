"""
BackgroundTaskWorker 单元测试

覆盖:
- _refund_credits: 原子退款 RPC 成功/跳过/异常
- _handle_timeout: chat/image/video 超时处理
- cleanup_stale_tasks: 超时清理逻辑
- _resolve_poll_interval: 轮询间隔自适应
"""

import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import pytest
from unittest.mock import AsyncMock, MagicMock, call, patch

from services.adapters.types import ImageGenerateResult, VideoGenerateResult, TaskStatus, ModelProvider

from services.background_task_worker import BackgroundTaskWorker, _resolve_poll_interval


# ── Fixtures ────────────────────────────────────────────────


class FakeMockDB:
    """模拟 Supabase Client"""

    def __init__(self):
        self._rpc_results = {}
        self._table_mock = MagicMock()
        # 链式调用默认返回自身
        self._table_mock.order.return_value = self._table_mock
        self._table_mock.limit.return_value = self._table_mock
        self._table_mock.gt.return_value = self._table_mock
        self._table_mock.select.return_value = self._table_mock
        self._table_mock.update.return_value = self._table_mock
        self._table_mock.eq.return_value = self._table_mock
        self._table_mock.in_.return_value = self._table_mock
        self._table_mock.is_.return_value = self._table_mock
        self._table_mock.execute.return_value = MagicMock(data=[])

    def table(self, name: str):
        return self._table_mock

    def set_rpc_result(self, name: str, data):
        self._rpc_results[name] = data

    def rpc(self, name: str, params: dict = None):
        mock = MagicMock()
        data = self._rpc_results.get(name, {})
        mock.execute.return_value = MagicMock(data=data)
        return mock


@pytest.fixture
def db():
    return FakeMockDB()


@pytest.fixture
def worker(db):
    with patch("services.background_task_worker.get_settings") as mock_settings:
        settings = MagicMock()
        settings.poll_interval_seconds = 0
        settings.callback_base_url = ""
        settings.kie_qps_limit = 50
        mock_settings.return_value = settings
        return BackgroundTaskWorker(db)


# ── _resolve_poll_interval 测试 ─────────────────────────────


class TestResolvePollInterval:

    def test_manual_override(self):
        """手动设置轮询间隔优先"""
        settings = MagicMock()
        settings.poll_interval_seconds = 30
        settings.callback_base_url = "http://example.com"
        assert _resolve_poll_interval(settings) == 30

    def test_with_webhook(self):
        """有回调时使用兜底模式（120s）"""
        settings = MagicMock()
        settings.poll_interval_seconds = 0
        settings.callback_base_url = "http://example.com"
        assert _resolve_poll_interval(settings) == 120

    def test_without_webhook(self):
        """无回调时使用主轮询模式（15s）"""
        settings = MagicMock()
        settings.poll_interval_seconds = 0
        settings.callback_base_url = ""
        assert _resolve_poll_interval(settings) == 15


# ── _refund_credits 测试 ────────────────────────────────────


class TestRefundCredits:

    @pytest.mark.asyncio
    async def test_refund_success(self, worker, db):
        """退款成功：RPC 返回 refunded=true"""
        db.set_rpc_result("atomic_refund_credits", {
            "refunded": True,
            "user_id": "user-1",
            "amount": 10
        })

        # 应该不抛异常
        await worker._refund_credits("tx-123")

    @pytest.mark.asyncio
    async def test_refund_skipped(self, worker, db):
        """退款跳过：事务非 pending 状态"""
        db.set_rpc_result("atomic_refund_credits", {
            "refunded": False,
            "reason": "status_confirmed"
        })

        # 静默跳过，不抛异常
        await worker._refund_credits("tx-123")

    @pytest.mark.asyncio
    async def test_refund_not_found(self, worker, db):
        """退款跳过：事务不存在"""
        db.set_rpc_result("atomic_refund_credits", {
            "refunded": False,
            "reason": "not_found"
        })

        await worker._refund_credits("tx-nonexistent")

    @pytest.mark.asyncio
    async def test_refund_rpc_exception(self, worker):
        """RPC 调用异常：捕获并记录，不向上抛"""
        worker.db = MagicMock()
        worker.db.rpc.side_effect = Exception("DB connection lost")

        # 不应向外抛异常
        await worker._refund_credits("tx-123")


# ── _handle_timeout 测试 ────────────────────────────────────


class TestHandleTimeout:

    @pytest.mark.asyncio
    async def test_unbound_kie_submission_records_manual_review_without_refund(self, worker, db):
        task = self._make_task("image", model_id="gpt-image-2-image-to-image", external_task_id=None)
        with patch("services.background_task_worker.TaskCompletionService") as service, \
             patch.object(worker, "_refund_credits", new_callable=AsyncMock) as refund, \
             patch.object(worker, "_release_task_slot", new_callable=AsyncMock) as release:
            await worker._handle_timeout(task, 10)
        service.assert_not_called()
        refund.assert_not_awaited()
        release.assert_not_awaited()
        query = db._table_mock
        query.update.assert_called_once_with({"error_message": "供应商受理情况待核对，请勿重复提交"})
        assert query.eq.call_args_list == [call("id", "task-1"), call("version", 5)]
        query.in_.assert_called_once_with("status", ["pending", "running"])
        assert query.is_.call_args_list == [call("error_message", "null"), call("external_task_id", "null")]
        query.execute.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("overrides", [{"version": None}, {"error_message": "existing review"}])
    async def test_unbound_timeout_preserves_existing_review_or_missing_version(self, worker, db, overrides):
        task = self._make_task("image", external_task_id=None, **overrides)
        await worker._handle_timeout(task, 10)
        db._table_mock.update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("external", ["ext-1", None])
    async def test_kie_timeout_never_directly_refunds_stale_snapshot(self, worker, db, external):
        task = self._make_task("image", model_id="gpt-image-2-image-to-image", external_task_id=external)
        db._table_mock.execute.side_effect = RuntimeError("DB unavailable")
        with patch("services.background_task_worker.TaskCompletionService") as service, \
             patch.object(worker, "_refund_credits", new_callable=AsyncMock) as refund, \
             patch.object(worker, "_release_task_slot", new_callable=AsyncMock) as release:
            await worker._handle_timeout(task, 10)
        if external is None:
            db._table_mock.execute.assert_called_once_with()
        else:
            db._table_mock.update.assert_not_called()
        service.assert_not_called()
        refund.assert_not_awaited()
        release.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_waiting_fallback_poll_resumes_without_provider_query(self, worker):
        task = self._make_task("image", model_id="gpt-image-2-image-to-image", request_params={
            "_kie_image_fetch_fallback": {"phase": "waiting", "original_task_id": "ext-1"},
        })
        with patch("services.background_task_worker.TaskCompletionService") as service, \
             patch("services.background_task_worker.create_image_adapter") as adapter:
            service.return_value.process_result = AsyncMock(return_value=True)
            await worker.query_and_process(task)
        adapter.assert_not_called()
        service.return_value.process_result.assert_awaited_once()
        order, receipt = service.return_value.process_result.await_args.args
        assert order == receipt.task_id == "ext-1"
        assert receipt.status == TaskStatus.FAILED and receipt.fail_code == "400"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [{"phase": "waiting"}, {"phase": "waiting", "original_task_id": "other"}])
    async def test_waiting_needs_bound_original(self, worker, state):
        task = self._make_task("image", model_id="gpt-image-2-image-to-image",
                               request_params={"_kie_image_fetch_fallback": state})
        with patch("services.background_task_worker.TaskCompletionService") as service, \
             patch("services.background_task_worker.create_image_adapter") as adapter:
            await worker.query_and_process(task)
        adapter.assert_not_called()
        service.assert_not_called()

    def _make_task(self, task_type: str = "chat", **overrides) -> dict:
        base = {
            "id": "task-1", "org_id": "org-1", "user_id": "user-1",
            "status": "running", "version": 5,
            "type": task_type,
            "external_task_id": "ext-1",
            "credit_transaction_id": "tx-1",
            "started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    async def test_chat_timeout_refunds_and_updates(self, worker, db):
        """chat 超时：直接退回积分 + 更新 task 状态"""
        db.set_rpc_result("atomic_refund_credits", {
            "refunded": True, "user_id": "u1", "amount": 5
        })

        task = self._make_task("chat")
        await worker._handle_timeout(task, 10)

        # 验证 task 表被更新为 failed
        db._table_mock.update.assert_called()
        update_args = db._table_mock.update.call_args[0][0]
        assert update_args["status"] == "failed"
        assert "超时" in update_args["error_message"]

    @pytest.mark.asyncio
    async def test_chat_timeout_no_transaction(self, worker, db):
        """chat 超时但无积分事务：只更新状态，不退款"""
        task = self._make_task("chat", credit_transaction_id=None)
        await worker._handle_timeout(task, 10)

        # task 表仍被更新
        db._table_mock.update.assert_called()

    @pytest.mark.asyncio
    @patch("services.task_utils.save_accumulated_to_message")
    async def test_chat_timeout_saves_accumulated_with_correct_type(self, mock_save, worker, db):
        """chat 超时回写时 task_type 应为实际任务类型"""
        mock_save.return_value = True
        task = self._make_task("chat",
            accumulated_content="部分内容",
            placeholder_message_id="msg-1",
            conversation_id="conv-1",
            model_id="gpt-4",
            client_task_id="client-1",
            credit_transaction_id=None,
        )
        await worker._handle_timeout(task, 10)

        mock_save.assert_called_once()
        call_kwargs = mock_save.call_args
        assert call_kwargs[1]["task_type"] == "chat"

    @pytest.mark.asyncio
    @patch("services.task_utils.save_accumulated_to_message")
    async def test_media_timeout_does_not_publish_partial_content(self, mock_save, worker, db):
        task = self._make_task("image", accumulated_content="partial", placeholder_message_id="msg-2",
                               conversation_id="conv-2", model_id="flux-pro", client_task_id="client-2")
        await worker._handle_timeout(task, 30)
        mock_save.assert_not_called()
        db._table_mock.update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind,receipt_type", [("image", ImageGenerateResult), ("video", VideoGenerateResult)])
    @pytest.mark.parametrize("outcome", ["accepted", "declined", "error"])
    async def test_timeout_waits_for_original_receipt(self, worker, db, kind, receipt_type, outcome):
        task = self._make_task(kind, model_id="test-model")
        receipt = receipt_type(task_id="ext-1", status=TaskStatus.FAILED, fail_code="400", fail_msg="Rejected")
        adapter = AsyncMock(provider=ModelProvider.KIE)
        adapter.query_task.return_value = receipt
        process = AsyncMock(return_value=outcome == "accepted")
        with patch(f"services.background_task_worker.create_{kind}_adapter", return_value=adapter), \
             patch("services.background_task_worker.TaskCompletionService") as service, \
             patch.object(worker, "_refund_credits") as refund, patch.object(worker, "_release_task_slot") as release:
            service.return_value.process_result = process
            await worker._handle_timeout(task, 30)
            db._table_mock.update.assert_not_called()
            service.assert_not_called()
            if outcome == "error":
                process.side_effect = RuntimeError("completion unavailable")
                with pytest.raises(RuntimeError, match="completion unavailable"):
                    await worker.query_and_process(task)
            else:
                await worker.query_and_process(task)
            process.assert_awaited_once_with("ext-1", receipt)
            adapter.query_task.assert_awaited_once_with("ext-1")
            adapter.close.assert_awaited_once_with()
            adapter.generate.assert_not_awaited()
            refund.assert_not_awaited()
            release.assert_not_awaited()
            db._table_mock.update.assert_called_once()
            assert set(db._table_mock.update.call_args.args[0]) == {"last_polled_at"}


# ── cleanup_stale_tasks 测试 ────────────────────────────────


class TestCleanupStaleTasks:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("elapsed_seconds,should_timeout", [
        (600, False), (804, False), (899, False), (900, False), (901, True),
    ])
    async def test_image_timeout_is_fifteen_minutes(self, worker, db, elapsed_seconds, should_timeout):
        now = datetime.now(timezone.utc)
        task = {
            "id": "image-task", "type": "image",
            "started_at": (now - timedelta(seconds=elapsed_seconds)).isoformat(),
        }
        db._table_mock.execute.return_value = MagicMock(data=[task])
        with patch("services.background_task_worker.datetime", wraps=datetime) as clock, \
             patch.object(worker, "_handle_timeout", new_callable=AsyncMock) as handle_timeout:
            clock.now.return_value = now
            await worker.cleanup_stale_tasks()
        if should_timeout:
            handle_timeout.assert_awaited_once_with(task, 15)
        else:
            handle_timeout.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_video_timeout_remains_thirty_minutes(self, worker, db):
        now = datetime.now(timezone.utc)
        tasks = [{
            "id": f"video-{minutes}", "type": "video",
            "started_at": (now - timedelta(minutes=minutes)).isoformat(),
        } for minutes in (20, 31)]
        db._table_mock.execute.return_value = MagicMock(data=tasks)
        with patch.object(worker, "_handle_timeout", new_callable=AsyncMock) as handle_timeout:
            await worker.cleanup_stale_tasks()
        handle_timeout.assert_awaited_once_with(tasks[1], 30)

    @pytest.mark.asyncio
    async def test_no_tasks(self, worker, db):
        """无任务时静默返回"""
        db._table_mock.execute.return_value = MagicMock(data=[])
        await worker.cleanup_stale_tasks()

    @pytest.mark.asyncio
    async def test_poll_skips_task_before_external_binding(self, worker, db):
        """Provider ID 尚未回填时不能拿本地 task ID 查询 Provider。"""
        db._table_mock.execute.return_value = MagicMock(data=[{
            "id": "local-task-1",
            "type": "image",
            "status": "pending",
            "external_task_id": None,
        }])

        with patch.object(worker, "query_and_process", new_callable=AsyncMock) as query:
            await worker.poll_pending_tasks()

        query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skip_task_without_started_at(self, worker, db):
        """跳过没有 started_at 的任务"""
        db._table_mock.execute.return_value = MagicMock(data=[
            {"id": "t1", "type": "chat", "started_at": None}
        ])

        with patch.object(worker, "_handle_timeout") as mock_timeout:
            await worker.cleanup_stale_tasks()
            mock_timeout.assert_not_called()

    @pytest.mark.asyncio
    async def test_timeout_chat_task(self, worker, db):
        """chat 任务超过 10 分钟触发超时"""
        old_time = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        db._table_mock.execute.return_value = MagicMock(data=[
            {"id": "t1", "type": "chat", "started_at": old_time}
        ])

        with patch.object(worker, "_handle_timeout", new_callable=AsyncMock) as mock_timeout:
            await worker.cleanup_stale_tasks()
            mock_timeout.assert_called_once()
            assert mock_timeout.call_args[0][1] == 10  # max_duration_minutes

    @pytest.mark.asyncio
    async def test_not_timeout_recent_task(self, worker, db):
        """未超时的任务不触发清理"""
        recent_time = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        db._table_mock.execute.return_value = MagicMock(data=[
            {"id": "t1", "type": "chat", "started_at": recent_time}
        ])

        with patch.object(worker, "_handle_timeout", new_callable=AsyncMock) as mock_timeout:
            await worker.cleanup_stale_tasks()
            mock_timeout.assert_not_called()

    @pytest.mark.asyncio
    async def test_actor_task_is_not_cleaned_by_legacy_worker(self, worker, db):
        old_time = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        db._table_mock.execute.return_value = MagicMock(data=[{
            "id": "actor-task",
            "type": "chat",
            "started_at": old_time,
            "delivery_context": {"actor": True},
        }])

        with patch.object(
            worker, "_handle_timeout", new_callable=AsyncMock,
        ) as mock_timeout:
            await worker.cleanup_stale_tasks()
            mock_timeout.assert_not_called()

    @pytest.mark.asyncio
    async def test_db_error_handled(self, worker, db):
        """DB 查询异常被捕获"""
        db._table_mock.execute.side_effect = Exception("connection lost")
        # 不应抛异常
        await worker.cleanup_stale_tasks()


# ── Slot 释放测试 ─────────────────────────────────────────────


class TestTimeoutSlotRelease:
    """_handle_timeout 后释放任务限制槽位"""

    def _make_task(self, task_type: str = "chat", **overrides) -> dict:
        base = {
            "id": "task-1",
            "type": task_type,
            "external_task_id": "ext-1",
            "user_id": "u1",
            "conversation_id": "conv1",
            "credit_transaction_id": "tx-1",
            "request_params": {"_task_slot_id": "slot-timeout-1"},
            "started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    @patch("services.task_limit_service.release_task_slot", new_callable=AsyncMock)
    async def test_chat_timeout_releases_slot(self, mock_release, worker, db):
        """chat 超时 fallback 路径后释放 slot"""
        db.set_rpc_result("atomic_refund_credits", {
            "refunded": True, "user_id": "u1", "amount": 5
        })
        task = self._make_task("chat")
        await worker._handle_timeout(task, 10)

        mock_release.assert_awaited_once_with(task)

    @pytest.mark.asyncio
    @patch("services.task_limit_service.release_task_slot", new_callable=AsyncMock)
    async def test_image_timeout_holds_slot_until_definitive_failure(self, mock_release, worker, db):
        from services.handlers.image_handler import ImageHandler
        from services.task_completion_service import TaskCompletionService

        task = self._make_task("image", status="running", version=5, org_id="org-1",
                               placeholder_message_id="msg-1", model_id="flux-pro")
        await worker._handle_timeout(task, 30)
        mock_release.assert_not_awaited()
        db._table_mock.update.assert_not_called()

        service = TaskCompletionService(db)
        service.get_task = MagicMock(return_value=task)
        db._table_mock.execute.return_value.data = [{"version": 6}]
        handler = ImageHandler(db)
        handler._get_task_context = MagicMock(return_value=task)
        handler._check_idempotency = MagicMock(return_value=None)
        handler._upsert_assistant_message = MagicMock(return_value=(MagicMock(), {}))
        handler._push_ws_message = AsyncMock()
        handler._record_knowledge_metric = AsyncMock()
        handler._extract_failure_knowledge = AsyncMock()
        handler._refund_credits = MagicMock()
        handler._fail_task = MagicMock(side_effect=lambda *a, **kw: task.update(status="failed"))
        service._create_handler = MagicMock(return_value=handler)
        receipt = ImageGenerateResult(task_id="ext-1", status=TaskStatus.FAILED,
                                      fail_code="400", fail_msg="Provider rejected")
        with patch("services.async_retry_service.AsyncRetryService.attempt_retry", return_value=False):
            assert await service._process_result_locked("ext-1", receipt)
            mock_release.assert_awaited_once_with(task)
            assert task["status"] == "failed"
            # 终态重复通知允许幂等释放槽位，不得再次退款或结算。
            assert await service._process_result_locked("ext-1", receipt)
        handler._refund_credits.assert_called_once_with("tx-1")
        handler._fail_task.assert_called_once_with("ext-1", "Provider rejected", task=task)
        service._create_handler.assert_called_once_with("image", org_id="org-1")

    @pytest.mark.asyncio
    @patch("services.task_limit_service.release_task_slot", new_callable=AsyncMock)
    async def test_no_slot_id_no_crash(self, mock_release, worker, db):
        """task 没有 slot_id 时 release 不崩溃"""
        task = self._make_task("chat", request_params={})
        await worker._handle_timeout(task, 10)

        # release_task_slot 被调用但内部会 early return（无 slot_id）
        mock_release.assert_awaited_once_with(task)
