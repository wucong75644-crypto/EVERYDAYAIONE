"""
Image Handler 智能重试测试

覆盖：
A. 同步重试（_attempt_image_sync_retry — API 调用失败时）
  - smart_mode + API 失败 → 换模型重试 → 成功
  - smart_mode + 重试也失败 → 返回 None
  - 非 smart_mode → 不重试
  - 重试时积分正确锁定/退回
  - 重试时 adapter 正确关闭

B. 异步重试（AsyncRetryService — Webhook 报告失败时）
  - smart_mode + Webhook 失败 → 换模型重提交
  - 非 smart_mode → 不重试
  - 超过重试上限 → 不重试
  - 非 image/video 类型 → 不重试
  - 路由失败 → 不重试
  - 重提交失败 → 不重试
"""

import json
from copy import deepcopy

from services.adapters.types import ModelProvider
from services.adapters.kie.client import KieAPIError
from tests.test_kie_cdn_chain_simulation import Database
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from schemas.message import GenerationType
from services.adapters.base import ImageGenerateResult, TaskStatus
from services.async_retry_service import AsyncRetryService
from services.handlers.image_handler import ImageHandler
from services.intent_router import RetryContext, RoutingDecision


# ============================================================
# Fixtures
# ============================================================

def pending_lock(tx_id):
    return dict(id=tx_id, type="lock", amount=5, status="pending", task_id="local_task_1",
                user_id="user_1", org_id="org_1", expires_at=None)


@pytest.fixture
def mock_db():
    # 同步重试仅在前一单明确拒绝且退款后取得新锁。
    db = Database()
    db.tables["tasks"] = [dict(id="local_task_1", external_task_id=None, version=1,
        client_task_id="client_1", status="pending", type="image", model_id="nano-banana",
        user_id="user_1", org_id="org_1", credit_transaction_id="old_tx", credits_locked=5,
        request_params={"_legacy_dispatch_v1": {"phase":"rejected", "tx":"old_tx"}})]
    db.tables["credit_transactions"] = [dict(pending_lock("old_tx"), status="refunded")]
    return db


def reserve_retry(handler):
    def reserve(**kwargs):
        assert kwargs["task_id"] == "local_task_1" and kwargs["amount"] == 5
        assert kwargs["user_id"] == "user_1" and kwargs["org_id"] == "org_1"
        handler.db.tables["credit_transactions"].append(pending_lock("tx_new"))
        return "tx_new"
    return reserve


@pytest.fixture
def handler(mock_db):
    instance = ImageHandler(mock_db)
    instance.org_id = "org_1"
    return instance


# ============================================================
# A. 同步重试测试（_attempt_image_sync_retry）
# ============================================================

class TestImageSyncRetry:

    @pytest.mark.asyncio
    async def test_smart_mode_retry_succeeds(self, handler):
        """smart_mode + API 失败 → 换模型重试 → 返回 ext_task_id"""
        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            return_value=MagicMock(task_id="new_ext_123")
        )

        with patch.object(handler, "_route_retry", new_callable=AsyncMock, return_value=decision), \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=reserve_retry(handler)):

            result = await handler._attempt_image_sync_retry(
                prompt="画一只猫",
                model_id="nano-banana",
                error="provider rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"wait_for_result": False, "prompt": "画一只猫", "size": "1:1"},
                user_id="user_1",
                per_image_credits=5,
                index=0,
                batch_id="batch_1",
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_task_1",
            )

            assert result == "new_ext_123"
            saved, = handler.db.tables["tasks"]
            assert saved["external_task_id"] == result and saved["credit_transaction_id"] == "tx_new"
            mock_new_adapter.generate.assert_awaited_once()
            mock_new_adapter.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_smart_mode_retry_also_fails(self, handler):
        """smart_mode + 重试也失败 → 返回 None"""
        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            side_effect=Exception("retry also failed")
        )

        # route_retry 第一次返回模型，第二次返回 None（已用完）
        with patch.object(handler, "_route_retry", new_callable=AsyncMock, side_effect=[decision, None]), \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=reserve_retry(handler)), \
             patch.object(handler, "_refund_credits") as mock_refund:

            result = await handler._attempt_image_sync_retry(
                prompt="画一只猫",
                model_id="nano-banana",
                error="provider rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"wait_for_result": False, "prompt": "画一只猫", "size": "1:1"},
                user_id="user_1",
                per_image_credits=5,
                index=0,
                batch_id="batch_1",
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_task_1",
            )

            assert result is None
            # 重试失败时积分应退回
            mock_refund.assert_called_once_with("tx_new")

    @pytest.mark.asyncio
    async def test_not_smart_mode_no_retry(self, handler):
        """非 smart_mode → 不重试，直接返回 None"""
        result = await handler._attempt_image_sync_retry(
            prompt="画一只猫",
            model_id="nano-banana",
            error="provider rejected",
            params={},  # 无 _is_smart_mode
            generate_kwargs={"wait_for_result": False, "prompt": "画一只猫"},
            user_id="user_1",
            per_image_credits=5,
            index=0,
            batch_id="batch_1",
            message_id="msg_1",
            conversation_id="conv_1",
            metadata=MagicMock(),
            local_task_id="local_task_1",
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_route_retry_returns_none_no_retry(self, handler):
        """route_retry 返回 None → 不重试"""
        with patch.object(handler, "_route_retry", new_callable=AsyncMock, return_value=None):
            result = await handler._attempt_image_sync_retry(
                prompt="画一只猫",
                model_id="nano-banana",
                error="provider rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"wait_for_result": False, "prompt": "画一只猫"},
                user_id="user_1",
                per_image_credits=5,
                index=0,
                batch_id="batch_1",
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_task_1",
            )

            assert result is None

    @pytest.mark.asyncio
    async def test_retry_adapter_closed(self, handler):
        """重试时 adapter 应被关闭（无论成功还是失败）"""
        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_new_adapter = AsyncMock()
        mock_new_adapter.provider = ModelProvider.KIE
        mock_new_adapter.generate = AsyncMock(
            side_effect=Exception("fail")
        )

        with patch.object(handler, "_route_retry", new_callable=AsyncMock, side_effect=[decision, None]), \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_new_adapter), \
             patch.object(handler, "_build_callback_url", return_value="http://cb"), \
             patch.object(handler, "_lock_credits", side_effect=reserve_retry(handler)), \
             patch.object(handler, "_refund_credits"):

            await handler._attempt_image_sync_retry(
                prompt="画一只猫",
                model_id="nano-banana",
                error="provider rejected",
                params={"_is_smart_mode": True},
                generate_kwargs={"wait_for_result": False, "prompt": "画一只猫", "size": "1:1"},
                user_id="user_1",
                per_image_credits=5,
                index=0,
                batch_id="batch_1",
                message_id="msg_1",
                conversation_id="conv_1",
                metadata=MagicMock(),
                local_task_id="local_task_1",
            )

            mock_new_adapter.close.assert_awaited_once()


# ============================================================
# B. 异步重试测试（AsyncRetryService）
# ============================================================

class TestAsyncRetryService:

    @pytest.fixture
    def retry_db(self):
        return Database()

    def claim(self, svc, task):
        # 完成服务已占有 version+1，数据库 JSON 列保持解析后的对象。
        current = deepcopy(task)
        current["version"] += 1
        if isinstance(current["request_params"], str):
            current["request_params"] = json.loads(current["request_params"])
        svc.db.tables["tasks"] = [current]
        svc.db.tables["credit_transactions"] = [pending_lock("old_tx")]
        return current

    @pytest.fixture
    def svc(self, retry_db):
        return AsyncRetryService(retry_db)

    def _make_task(self, **overrides):
        """创建测试 task dict"""
        task = {
            "id": "local_task_1",
            "external_task_id": "ext_001",
            "org_id": "org_1", "version": 1, "status": "pending", "client_task_id": "client_1",
            "type": "image",
            "user_id": "user_1",
            "model_id": "nano-banana",
            "credits_locked": 5,
            "credit_transaction_id": "old_tx",
            "request_params": {
                "prompt": "画一只猫",
                "_is_smart_mode": True,
                "aspect_ratio": "1:1",
                "output_format": "png",
            },
        }
        task.update(overrides)
        return task

    def _make_fail_result(self, msg="API error"):
        return ImageGenerateResult(
            task_id="ext_001",
            status=TaskStatus.FAILED,
            fail_code="ERROR",
            fail_msg=msg,
        )

    @pytest.mark.asyncio
    async def test_smart_retry_succeeds(self, svc):
        """smart_mode + Webhook 失败 → 换模型重提交 → 返回 True"""
        task = self._make_task()
        result = self._make_fail_result()

        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_adapter = AsyncMock()
        mock_adapter.provider = ModelProvider.KIE
        mock_adapter.generate = AsyncMock(
            return_value=MagicMock(task_id="new_ext_002")
        )

        with patch("services.intent_router.IntentRouter") as MockRouter, \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_adapter), \
             patch("services.handlers.base.BaseHandler._build_callback_url", return_value="http://cb"), \
             patch("services.handlers.mixins.CreditMixin._lock_credits", return_value="new_tx"), \
             patch("services.handlers.mixins.CreditMixin._refund_credits"):

            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(return_value=decision)
            MockRouter.return_value = mock_router

            current = self.claim(svc, task)
            retried = await svc.attempt_retry(task, result)

            assert retried is True
            assert current["external_task_id"] == mock_adapter.generate.return_value.task_id
            assert current["credit_transaction_id"] == "old_tx"
            assert current["request_params"]["_legacy_dispatch_v1"]["prior_orders"] == ["ext_001"]
            mock_adapter.generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_not_smart_mode_no_retry(self, svc):
        """非 smart_mode → 不重试"""
        task = self._make_task(request_params={"prompt": "test"})
        result = self._make_fail_result()

        retried = await svc.attempt_retry(task, result)
        assert retried is False

    @pytest.mark.asyncio
    async def test_max_retries_exceeded(self, svc):
        """已达重试上限 → 不重试"""
        task = self._make_task(request_params={
            "prompt": "test",
            "_is_smart_mode": True,
            "_retry_count": 2,
        })
        result = self._make_fail_result()

        retried = await svc.attempt_retry(task, result)
        assert retried is False

    @pytest.mark.asyncio
    async def test_non_media_type_no_retry(self, svc):
        """非 image/video 类型 → 不重试"""
        task = self._make_task(type="chat")
        result = self._make_fail_result()

        retried = await svc.attempt_retry(task, result)
        assert retried is False

    @pytest.mark.asyncio
    async def test_route_retry_returns_none(self, svc):
        """路由返回 None → 不重试"""
        task = self._make_task()
        result = self._make_fail_result()

        with patch("services.intent_router.IntentRouter") as MockRouter:
            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(return_value=None)
            MockRouter.return_value = mock_router

            self.claim(svc, task)
            retried = await svc.attempt_retry(task, result)
            assert retried is False

    @pytest.mark.asyncio
    async def test_route_retry_exception(self, svc):
        """路由抛异常 → 不重试"""
        task = self._make_task()
        result = self._make_fail_result()

        with patch("services.intent_router.IntentRouter") as MockRouter:
            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(
                side_effect=Exception("router error")
            )
            MockRouter.return_value = mock_router

            self.claim(svc, task)
            retried = await svc.attempt_retry(task, result)
            assert retried is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("definite", [True, False])
    async def test_resubmit_fails(self, svc, definite):
        """明确拒绝可结算旧单，其他异常保持待核。"""
        task = self._make_task()
        result = self._make_fail_result()

        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_adapter = AsyncMock()
        mock_adapter.provider = ModelProvider.KIE
        rejection = KieAPIError("invalid image", status_code=400)
        rejection.definitive_rejection = True
        mock_adapter.generate = AsyncMock(side_effect=rejection if definite else Exception("adapter error"))

        with patch("services.intent_router.IntentRouter") as MockRouter, \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_adapter), \
             patch("services.handlers.base.BaseHandler._build_callback_url", return_value="http://cb"), \
             patch("services.handlers.mixins.CreditMixin._lock_credits", return_value="new_tx"), \
             patch("services.handlers.mixins.CreditMixin._refund_credits"):

            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(return_value=decision)
            MockRouter.return_value = mock_router

            current = self.claim(svc, task)
            retried = await svc.attempt_retry(task, result)
            mock_adapter.generate.assert_awaited_once()
            assert svc.db.tables["credit_transactions"] == [pending_lock("old_tx")]
            if not definite:
                assert retried is True and current["external_task_id"] is None
                assert current["request_params"]["_legacy_dispatch_v1"]["phase"] == "uncertain"
                return
            assert retried is False
            assert current["external_task_id"] == "ext_001"
            assert current["request_params"]["_legacy_dispatch_v1"]["phase"] == "retry_rejected"

    @pytest.mark.asyncio
    async def test_string_request_params_parsed(self, svc):
        """request_params 为 JSON 字符串时能正确解析"""
        params = json.dumps({
            "prompt": "test",
            "_is_smart_mode": True,
        })
        task = self._make_task(request_params=params)
        result = self._make_fail_result()

        decision = RoutingDecision(
            generation_type=GenerationType.IMAGE,
            recommended_model="google/nano-banana",
            routed_by="model",
        )

        mock_adapter = AsyncMock()
        mock_adapter.provider = ModelProvider.KIE
        mock_adapter.generate = AsyncMock(
            return_value=MagicMock(task_id="new_ext")
        )

        with patch("services.intent_router.IntentRouter") as MockRouter, \
             patch("services.adapters.factory.create_image_adapter", return_value=mock_adapter), \
             patch("services.handlers.base.BaseHandler._build_callback_url", return_value="http://cb"), \
             patch("services.handlers.mixins.CreditMixin._lock_credits", return_value="new_tx"), \
             patch("services.handlers.mixins.CreditMixin._refund_credits"):

            mock_router = AsyncMock()
            mock_router.route_retry = AsyncMock(return_value=decision)
            MockRouter.return_value = mock_router

            current = self.claim(svc, task)
            retried = await svc.attempt_retry(task, result)
            assert retried is True
            assert current["external_task_id"] == mock_adapter.generate.return_value.task_id
            assert current["credit_transaction_id"] == "old_tx"
            assert current["request_params"]["_legacy_dispatch_v1"]["prior_orders"] == ["ext_001"]
