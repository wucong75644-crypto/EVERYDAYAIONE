"""
Video Handler 智能重试测试

覆盖：
- smart_mode + API 失败 → 换模型重试 → 成功
- smart_mode + 重试也失败 → 抛出原始异常
- 非 smart_mode → 不重试
- route_retry 返回 None → 不重试
- 重试时 adapter 正确关闭 + 积分正确退回
- AsyncRetryService 对 video 类型的支持
"""

from copy import deepcopy
from services.adapters.types import ModelProvider
from services.handlers.base import TaskMetadata
from tests.test_kie_cdn_chain_simulation import Database
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from schemas.message import GenerationType
from services.adapters.base import VideoGenerateResult, TaskStatus
from services.async_retry_service import AsyncRetryService
from services.handlers.video_handler import VideoHandler
from services.intent_router import RoutingDecision


# ============================================================
# Fixtures
# ============================================================


def lock(tx_id, task_id, amount=31):
    return dict(id=tx_id, task_id=task_id, amount=amount, user_id="user_1", org_id="org_1",
                type="lock", status="pending", expires_at=None)


@pytest.fixture
def handler():
    db = Database()
    db.tables["users"][0]["id"] = "user_1"
    instance = VideoHandler(db)
    instance.org_id = "org_1"
    return instance


def new_lock(handler, tx_id):
    def reserve(*, task_id, user_id, org_id, amount, reason):
        assert user_id == "user_1" and org_id == "org_1"
        handler.db.tables["credit_transactions"].append(lock(tx_id, task_id, amount))
        return tx_id
    return reserve


class TestVideoTaskLifecycle:
    """视频任务必须先创建本地 task，再绑定 Provider 外部 ID。"""

    @pytest.mark.asyncio
    async def test_local_task_is_saved_before_provider_and_then_bound(self, handler):
        events = []
        adapter = AsyncMock()
        adapter.provider = ModelProvider.KIE

        async def generate(**kwargs):
            row, = handler.db.tables["tasks"]
            assert row["external_task_id"] is None
            assert row["request_params"]["_legacy_dispatch_v1"]["phase"] == "submitting"
            events.append("generate")
            return MagicMock(task_id="video_ext_1")

        adapter.generate = AsyncMock(side_effect=generate)

        handler._check_balance = MagicMock()
        handler._lock_credits = MagicMock(side_effect=new_lock(handler, "tx_video_1"))
        save = handler._save_task

        def save_task(**kwargs):
            events.append(("save", kwargs))
            return save(**kwargs)

        handler._save_task = MagicMock(side_effect=save_task)

        with patch("config.kie_models.calculate_video_cost", return_value={"user_credits": 10}), \
             patch("services.adapters.factory.create_video_adapter", return_value=adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"):
            result = await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "sora-2-text-to-video", "_org_id": "org_1"},
                metadata=TaskMetadata(client_task_id="client_video_1"),
            )

        assert result == "client_video_1"
        assert [event[0] if isinstance(event, tuple) else event for event in events] == [
            "save", "generate",
        ]
        local_task_id = handler._lock_credits.call_args.kwargs["task_id"]
        save_kwargs = handler._save_task.call_args.kwargs
        assert save_kwargs["task_id"] == local_task_id
        assert save_kwargs["local_task_id"] == local_task_id
        assert save_kwargs["defer_external_task_id"] is True
        row, = handler.db.tables["tasks"]
        assert row["id"] == local_task_id and row["external_task_id"] == "video_ext_1"
        assert row["request_params"]["_legacy_dispatch_v1"]["phase"] == "accepted"

    @pytest.mark.asyncio
    async def test_pre_save_failure_does_not_call_provider_and_refunds(self, handler):
        adapter = AsyncMock()
        adapter.provider = ModelProvider.KIE
        handler._check_balance = MagicMock()
        handler._lock_credits = MagicMock(side_effect=new_lock(handler, "tx_video_1"))
        handler._save_task = MagicMock(side_effect=RuntimeError("turn mismatch"))
        handler._refund_credits = MagicMock()

        with patch("config.kie_models.calculate_video_cost", return_value={"user_credits": 10}), \
             patch("services.adapters.factory.create_video_adapter", return_value=adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             pytest.raises(RuntimeError, match="turn mismatch"):
            await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "sora-2-text-to-video", "_org_id": "org_1"},
                metadata=TaskMetadata(client_task_id="client_video_1"),
            )

        adapter.generate.assert_not_called()
        adapter.close.assert_awaited_once()
        handler._refund_credits.assert_called_once_with("tx_video_1")

    @pytest.mark.asyncio
    async def test_provider_failure_marks_the_precreated_task_failed(self, handler):
        adapter = AsyncMock()
        adapter.provider = ModelProvider.KIE
        adapter.generate = AsyncMock(side_effect=RuntimeError("provider down"))
        handler._check_balance = MagicMock()
        handler._lock_credits = MagicMock(side_effect=new_lock(handler, "tx_video_1"))
        handler._refund_credits = MagicMock()

        with patch("config.kie_models.calculate_video_cost", return_value={"user_credits": 10}), \
             patch("services.adapters.factory.create_video_adapter", return_value=adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             pytest.raises(RuntimeError, match="provider down"):
            await handler.start(
                message_id="msg_1",
                conversation_id="conv_1",
                user_id="user_1",
                content=[],
                params={"model": "sora-2-text-to-video", "_org_id": "org_1"},
                metadata=TaskMetadata(client_task_id="client_video_1"),
            )

        local_task_id = handler._lock_credits.call_args.kwargs["task_id"]
        row, = handler.db.tables["tasks"]
        assert row["id"] == local_task_id and row["status"] == "failed"
        assert row["request_params"]["_legacy_dispatch_v1"]["phase"] == "rejected"
        handler._refund_credits.assert_called_once_with("tx_video_1")


# ============================================================
# A. 同步重试测试（_attempt_video_sync_retry）
# ============================================================


class TestVideoSyncRetry:

    @pytest.fixture(autouse=True)
    def rejected(self, handler):
        local = "local_video_task_1"
        handler.db.tables["tasks"] = [dict(id=local, status="pending", version=1, type="video",
            user_id="user_1", org_id="org_1", client_task_id="client_task_1", model_id="sora-2-text-to-video",
            credits_locked=31, credit_transaction_id="old_tx", external_task_id=None,
            request_params={"_legacy_dispatch_v1": dict(phase="rejected", duration_seconds=10, tx="old_tx")})]
        handler.db.tables["credit_transactions"] = [dict(lock("old_tx", local), status="refunded")]

    @pytest.mark.asyncio
    async def test_smart_mode_retry_succeeds(self, handler):
        """smart_mode + API 失败 → 换模型重试 → 返回 client_task_id"""
        decision = RoutingDecision(
            generation_type=GenerationType.VIDEO,
            recommended_model="sora-2-image-to-video",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            return_value=MagicMock(task_id="new_video_ext")
        )

        with patch.object(handler, "_route_retry", new_callable=AsyncMock, return_value=decision), \
             patch("services.adapters.factory.create_video_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=new_lock(handler, "tx_new")):

            result = await handler._attempt_video_sync_retry(
                prompt="一只猫在跳舞",
                model_id="sora-2-text-to-video",
                error="rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"duration_seconds": 10, "wait_for_result": False, "image_urls": ["https://cdn.example.com/a.png"], "prompt": "一只猫在跳舞", "aspect_ratio": "16:9"},
                user_id="user_1",
                credits_to_lock=31,
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(client_task_id="client_task_1"),
                local_task_id="local_video_task_1",
            )

            assert result == "client_task_1"
            mock_new_adapter.generate.assert_awaited_once()
            mock_new_adapter.close.assert_awaited_once()
            row, = handler.db.tables["tasks"]
            assert row["id"] == "local_video_task_1" and row["credit_transaction_id"] == "tx_new"
            assert row["external_task_id"] == "new_video_ext"
            assert row["request_params"]["_legacy_dispatch_v1"]["duration_seconds"] == 10
            assert mock_new_adapter.generate.await_args.kwargs["duration_seconds"] == 10

    @pytest.mark.asyncio
    async def test_smart_mode_retry_also_fails(self, handler):
        """smart_mode + 重试也失败 → 返回 None"""
        decision = RoutingDecision(
            generation_type=GenerationType.VIDEO,
            recommended_model="sora-2-image-to-video",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            side_effect=Exception("retry also failed")
        )

        with patch.object(handler, "_route_retry", new_callable=AsyncMock, side_effect=[decision, None]), \
             patch("services.adapters.factory.create_video_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=new_lock(handler, "tx_new")), \
             patch.object(handler, "_refund_credits") as mock_refund:

            result = await handler._attempt_video_sync_retry(
                prompt="一只猫在跳舞",
                model_id="sora-2-text-to-video",
                error="rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"duration_seconds": 10, "wait_for_result": False, "image_urls": ["https://cdn.example.com/a.png"], "prompt": "一只猫在跳舞"},
                user_id="user_1",
                credits_to_lock=31,
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(client_task_id="client_task_1"),
                local_task_id="local_video_task_1",
            )

            assert result is None
            mock_refund.assert_called_once_with("tx_new")

    @pytest.mark.asyncio
    async def test_not_smart_mode_no_retry(self, handler):
        """非 smart_mode → 直接返回 None"""
        result = await handler._attempt_video_sync_retry(
            prompt="test",
            model_id="sora-2-text-to-video",
            error="error",
            params={},
            generate_kwargs={"duration_seconds": 10, "wait_for_result": False, "image_urls": ["https://cdn.example.com/a.png"], "prompt": "test"},
            user_id="user_1",
            credits_to_lock=31,
            message_id="msg_1",
            conversation_id="conv_1",
            metadata=MagicMock(),
            local_task_id="local_video_task_1",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_route_retry_returns_none(self, handler):
        """route_retry 返回 None → 不重试"""
        with patch.object(handler, "_route_retry", new_callable=AsyncMock, return_value=None):
            result = await handler._attempt_video_sync_retry(
                prompt="test",
                model_id="sora-2-text-to-video",
                error="error",
                params={"_is_smart_mode": True},
                generate_kwargs={"duration_seconds": 10, "wait_for_result": False, "image_urls": ["https://cdn.example.com/a.png"], "prompt": "test"},
                user_id="user_1",
                credits_to_lock=31,
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_video_task_1",
            )
            assert result is None

    @pytest.mark.asyncio
    async def test_retry_adapter_closed(self, handler):
        """重试时 adapter 应被关闭"""
        decision = RoutingDecision(
            generation_type=GenerationType.VIDEO,
            recommended_model="sora-2-image-to-video",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            side_effect=Exception("fail")
        )

        with patch.object(handler, "_route_retry", new_callable=AsyncMock, side_effect=[decision, None]), \
             patch("services.adapters.factory.create_video_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=new_lock(handler, "tx_new")), \
             patch.object(handler, "_refund_credits"):

            await handler._attempt_video_sync_retry(
                prompt="test",
                model_id="sora-2-text-to-video",
                error="rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"duration_seconds": 10, "wait_for_result": False, "image_urls": ["https://cdn.example.com/a.png"], "prompt": "test"},
                user_id="user_1",
                credits_to_lock=31,
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_video_task_1",
            )

            mock_new_adapter.close.assert_awaited_once()


# ============================================================
# B. 异步重试测试（AsyncRetryService — video 类型）
# ============================================================


class TestAsyncRetryServiceVideo:

    @pytest.fixture
    def retry_db(self):
        return Database()

    @pytest.fixture
    def svc(self, retry_db):
        return AsyncRetryService(retry_db)

    def _make_video_task(self, **overrides):
        task = {
            "id": "local_video_task_1",
            "external_task_id": "vid_001",
            "type": "video",
            "user_id": "user_1",
            "model_id": "legacy-text-to-video",
            "credits_locked": 31, "status": "pending", "version": 1, "org_id": "org_1",
            "client_task_id": "client_task_1",
            "credit_transaction_id": "old_tx",
            "request_params": {
                "prompt": "一只猫在跳舞",
                "_is_smart_mode": True,
                "aspect_ratio": "16:9",
                "_legacy_dispatch_v1": dict(phase="accepted", model="legacy-text-to-video",
                                            receipt="vid_001", duration_seconds=10, tx="old_tx"),
            },
        }
        task.update(overrides)
        return task

    def _make_fail_result(self):
        return VideoGenerateResult(
            task_id="vid_001",
            status=TaskStatus.FAILED,
            fail_code="ERROR",
            fail_msg="generation failed",
        )

    @pytest.mark.asyncio
    async def test_video_async_retry_succeeds(self, svc):
        """video 类型 Webhook 失败 → 换模型重提交"""
        task = self._make_video_task()
        result = self._make_fail_result()

        decision = RoutingDecision(
            generation_type=GenerationType.VIDEO,
            recommended_model="sora-2-text-to-video",
            routed_by="model",
        )

        mock_adapter = AsyncMock()
        mock_adapter.provider = ModelProvider.KIE
        mock_adapter.generate = AsyncMock(
            return_value=MagicMock(task_id="new_vid_002")
        )

        with patch("services.intent_router.IntentRouter") as MockRouter, \
             patch("services.adapters.factory.create_video_adapter", return_value=mock_adapter), \
             patch("services.handlers.base.BaseHandler._build_callback_url", return_value="http://cb"), \
             patch("services.handlers.mixins.CreditMixin._lock_credits", return_value="new_tx"), \
             patch("services.handlers.mixins.CreditMixin._refund_credits"):

            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(return_value=decision)
            MockRouter.return_value = mock_router

            svc.db.tables["tasks"] = [dict(deepcopy(task), version=task["version"] + 1)]
            svc.db.tables["credit_transactions"] = [lock("old_tx", task["id"])]
            retried = await svc.attempt_retry(task, result)
            assert retried is True
            row, = svc.db.tables["tasks"]
            assert row["external_task_id"] == "new_vid_002" and row["credit_transaction_id"] == "old_tx"
            assert row["request_params"]["_legacy_dispatch_v1"]["prior_orders"] == ["vid_001"]
            assert mock_adapter.generate.await_args.kwargs["duration_seconds"] == 10
            assert mock_adapter.generate.await_args.kwargs["prompt"] == task["request_params"]["prompt"]
            mock_adapter.generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_video_not_smart_mode(self, svc):
        """非 smart_mode video → 不重试"""
        task = self._make_video_task(request_params={
            "prompt": "test",
        })
        result = self._make_fail_result()

        retried = await svc.attempt_retry(task, result)
        assert retried is False
