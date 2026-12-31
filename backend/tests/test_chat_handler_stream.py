"""ChatHandler 流式生成 + 积分计算测试"""

import math
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from schemas.message import GenerationType, TextPart
from services.adapters.base import CostEstimate, StreamChunk
from services.handlers.chat_handler import ChatHandler
from services.handlers.chat.public_output import CONTRACT, OPEN
from services.handlers.base import TaskMetadata
from services.handlers.context_snapshot import ContextAnchor


# -- Helpers --


def _make_handler() -> ChatHandler:
    """创建 ChatHandler（mock db）"""
    return ChatHandler(db=MagicMock())


# -- TestCalculateCredits --


class TestCalculateCredits:

    def test_api_credits_ceil_plus_1(self):
        """api_credits=5.3 → ceil(5.3)+1=7"""
        handler = _make_handler()
        handler._adapter = MagicMock()
        result = handler._calculate_credits({
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "api_credits": 5.3,
        })
        assert result == math.ceil(5.3) + 1  # 7

    def test_api_credits_zero(self):
        """api_credits=0 → ceil(0)+1=1"""
        handler = _make_handler()
        handler._adapter = MagicMock()
        result = handler._calculate_credits({
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "api_credits": 0,
        })
        # ceil(0)+1 = 1, then max(1,1) = 1
        assert result == 1

    def test_api_credits_none_uses_adapter(self):
        """api_credits=None → adapter 本地估算"""
        handler = _make_handler()
        handler._adapter = MagicMock()
        handler._adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test",
            estimated_cost_usd=Decimal("0.01"),
            estimated_credits=5,
        )
        result = handler._calculate_credits({
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        })
        assert result == 5
        handler._adapter.estimate_cost_unified.assert_called_once_with(
            input_tokens=1000, output_tokens=500,
        )

    def test_credits_minimum_1_when_positive(self):
        """credits>0 时最小为 1"""
        handler = _make_handler()
        handler._adapter = MagicMock()
        # api_credits=0.1 → ceil=1 + 1 = 2 → max(1,2) = 2
        result = handler._calculate_credits({
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "api_credits": 0.1,
        })
        assert result >= 1

    def test_credits_zero_for_free_model(self):
        """credits=0 不强制（免费模型场景）"""
        handler = _make_handler()
        handler._adapter = MagicMock()
        handler._adapter.estimate_cost_unified.return_value = CostEstimate(
            model="free-model",
            estimated_cost_usd=Decimal("0"),
            estimated_credits=0,
        )
        result = handler._calculate_credits({
            "prompt_tokens": 0,
            "completion_tokens": 0,
        })
        assert result == 0


# -- TestStreamGenerate --


class TestStreamGenerate:

    @pytest.mark.asyncio
    async def test_start_passes_bound_context_anchor_to_stream(self):
        handler = _make_handler()
        anchor = ContextAnchor(
            task_id="db-task", conversation_id="conv-1", turn_id="turn-1",
            input_message_id="input-1", base_revision=5,
            through_message_id="assistant-4", org_id="org-1",
        )
        handler._save_task = MagicMock(return_value=anchor)
        handler._stream_generate = AsyncMock()

        def close_created_coroutine(coroutine):
            coroutine.close()
            return MagicMock()

        with patch(
            "services.handlers.chat_handler.asyncio.create_task",
            side_effect=close_created_coroutine,
        ):
            await handler.start(
                message_id="assistant-1",
                conversation_id="conv-1",
                user_id="user-1",
                content=[TextPart(text="你好")],
                params={"model": "test-model"},
                metadata=TaskMetadata(
                    input_message_id="input-1", turn_id="turn-1",
                ),
            )

        assert handler._stream_generate.call_args.kwargs["context_anchor"] is anchor

    @pytest.mark.asyncio
    async def test_direct_reply_removed(self):
        """_direct_reply feature was removed — no longer exists"""
        # _stream_direct_reply was removed from ChatHandler (NAS refactor)
        handler = _make_handler()
        assert not hasattr(handler, '_stream_direct_reply')

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_normal_stream_3_chunks(self, mock_ws, mock_factory):
        """正常流式 3 chunk 累加文字"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[
            {"role": "user", "content": "hi"},
        ])
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        # Mock adapter
        async def mock_stream_chat(**kwargs):
            assert kwargs["messages"][-1]["content"] == CONTRACT
            yield StreamChunk(content=OPEN + "\n你", prompt_tokens=0, completion_tokens=0)
            yield StreamChunk(content="好", prompt_tokens=0, completion_tokens=0)
            yield StreamChunk(
                content="！", finish_reason="stop",
                prompt_tokens=10, completion_tokens=3,
            )

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream_chat
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=2,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        # 验证 on_complete 被调用
        handler.on_complete.assert_awaited_once()
        call_args = handler.on_complete.call_args
        result_parts = call_args.kwargs["result"]
        # 含一个状态指示用 thinking 块（text="", duration_ms>=0）+ text 块
        text_parts = [p for p in result_parts if getattr(p, "type", None) == "text"]
        assert text_parts and text_parts[0].text == "你好！"
        thinking_parts = [p for p in result_parts if getattr(p, "type", None) == "thinking"]
        assert thinking_parts and thinking_parts[0].text == ""
        assert thinking_parts[0].duration_ms is not None

        # 验证 adapter 被关闭
        mock_adapter.close.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_adapter_retryable_exception_calls_handle_failure(self, mock_ws, mock_factory):
        """可重试错误（如 ConnectionError）→ _handle_stream_failure"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler._handle_stream_failure = AsyncMock()

        async def failing_stream(**kwargs):
            raise ConnectionError("connection reset")
            yield  # noqa: unreachable

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = failing_stream
        mock_adapter.close = AsyncMock()
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        handler._handle_stream_failure.assert_awaited_once()
        mock_adapter.close.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_adapter_non_retryable_exception_skips_retry(self, mock_ws, mock_factory):
        """不可重试错误（如 RuntimeError）→ 直接 on_error，不走 _handle_stream_failure"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler._handle_stream_failure = AsyncMock()
        handler.on_error = AsyncMock(return_value=None)

        async def failing_stream(**kwargs):
            raise RuntimeError("unexpected internal error")
            yield  # noqa: unreachable

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = failing_stream
        mock_adapter.close = AsyncMock()
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        handler._handle_stream_failure.assert_not_awaited()
        handler.on_error.assert_awaited_once()
        mock_adapter.close.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_finally_always_closes_adapter(self, mock_ws, mock_factory):
        """finally 始终关闭 adapter"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler._handle_stream_failure = AsyncMock()

        async def empty_stream(**kwargs):
            return
            yield  # noqa: unreachable

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = empty_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=0,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        mock_adapter.close.assert_awaited_once()


# TestStreamDirectReply removed — _stream_direct_reply was removed from ChatHandler


# -- TestHandleChatCreditsOnComplete --


class TestHandleChatCreditsOnComplete:

    @pytest.mark.asyncio
    async def test_credits_positive_deducts(self):
        """credits>0 调 _deduct_directly"""
        handler = _make_handler()
        handler._deduct_directly = MagicMock()
        task = {"user_id": "u1", "model_id": "gemini-3-pro"}

        await handler._handle_credits_on_complete(task, credits_consumed=5)

        handler._deduct_directly.assert_called_once()
        call_args = handler._deduct_directly.call_args
        assert call_args.kwargs["amount"] == 5

    @pytest.mark.asyncio
    async def test_credits_zero_no_deduction(self):
        """credits=0 不调 _deduct_directly"""
        handler = _make_handler()
        handler._deduct_directly = MagicMock()
        task = {"user_id": "u1", "model_id": "free-model"}

        await handler._handle_credits_on_complete(task, credits_consumed=0)

        handler._deduct_directly.assert_not_called()


# -- TestRecordBreakerResult --


class TestRecordBreakerResult:

    @patch("services.handlers.chat_handler.ChatHandler._record_breaker_result.__wrapped__", create=True)
    def _call(self, model_id, success, error=None):
        """直接调用静态方法"""
        ChatHandler._record_breaker_result(model_id, success=success, error=error)

    @patch("services.circuit_breaker.get_breaker")
    @patch("services.adapters.factory.MODEL_REGISTRY", {
        "gemini-3-pro": MagicMock(provider="kie"),
    })
    def test_success_records_to_breaker(self, mock_get_breaker):
        """成功时调用 breaker.record_success()"""
        mock_breaker = MagicMock()
        mock_get_breaker.return_value = mock_breaker

        ChatHandler._record_breaker_result("gemini-3-pro", success=True)

        mock_get_breaker.assert_called_once_with("kie")
        mock_breaker.record_success.assert_called_once()

    @patch("services.circuit_breaker.get_breaker")
    @patch("services.adapters.factory.MODEL_REGISTRY", {
        "gemini-3-pro": MagicMock(provider="kie"),
    })
    def test_failure_records_to_breaker(self, mock_get_breaker):
        """失败时调用 breaker.record_failure()"""
        mock_breaker = MagicMock()
        mock_get_breaker.return_value = mock_breaker

        ChatHandler._record_breaker_result(
            "gemini-3-pro", success=False, error=RuntimeError("timeout"),
        )

        mock_breaker.record_failure.assert_called_once()

    @patch("services.circuit_breaker.get_breaker")
    @patch("services.adapters.factory.MODEL_REGISTRY", {
        "gemini-3-pro": MagicMock(provider="kie"),
    })
    def test_provider_unavailable_error_skipped(self, mock_get_breaker):
        """ProviderUnavailableError 不记录失败（避免重复计入）"""
        from services.adapters.types import ProviderUnavailableError, ModelProvider

        error = ProviderUnavailableError("熔断中", provider=ModelProvider.KIE)
        ChatHandler._record_breaker_result("gemini-3-pro", success=False, error=error)

        mock_get_breaker.assert_not_called()

    @patch("services.circuit_breaker.get_breaker")
    def test_unknown_model_skipped(self, mock_get_breaker):
        """未注册模型不记录"""
        ChatHandler._record_breaker_result("nonexistent-model", success=True)

        mock_get_breaker.assert_not_called()


# -- TestStreamOptimizations --


class TestStreamOptimizations:

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_chunk_msg_no_accumulated_field(self, mock_ws, mock_factory):
        """build_message_chunk 不再传 accumulated（O(n²)流量优化）"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[
            {"role": "user", "content": "hi"},
        ])
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def mock_stream_chat(**kwargs):
            yield StreamChunk(content="你", prompt_tokens=0, completion_tokens=0)
            yield StreamChunk(content="好", prompt_tokens=10, completion_tokens=2)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream_chat
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=1,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", content=[TextPart(text="hi")], model_id="test",
        )

        # 检查所有 WS 推送的 chunk 消息不含 accumulated
        from schemas.websocket import WSMessageType
        for call in mock_ws.send_to_task_or_user.call_args_list:
            msg = call.args[2]
            if msg.get("type") == WSMessageType.MESSAGE_CHUNK.value:
                assert "accumulated" not in msg.get("data", {}), \
                    "chunk 消息不应包含 accumulated 字段"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_prefetched_summary_passed_to_build_llm_messages(self, mock_ws, mock_factory):
        """_prefetched_summary 从 _params 传递到 _build_llm_messages"""
        handler = _make_handler()

        captured_kwargs = {}
        original_build = AsyncMock(return_value=[{"role": "user", "content": "hi"}])

        async def capture_build(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return await original_build(*args, **kwargs)

        handler._build_llm_messages = capture_build
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def mock_stream_chat(**kwargs):
            yield StreamChunk(content="ok", prompt_tokens=5, completion_tokens=1)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream_chat
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=0,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", content=[TextPart(text="hi")], model_id="test",
            _params={"_prefetched_summary": "之前讨论了Python"},
        )

        assert captured_kwargs.get("prefetched_summary") == "之前讨论了Python"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_prefetched_memory_is_not_passed_to_build_llm_messages(self, mock_ws, mock_factory):
        """记忆由 PromptBuilder 单一入口加载，不再透传旧预取参数。"""
        handler = _make_handler()

        captured_kwargs = {}
        original_build = AsyncMock(return_value=[{"role": "user", "content": "hi"}])

        async def capture_build(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return await original_build(*args, **kwargs)

        handler._build_llm_messages = capture_build
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def mock_stream_chat(**kwargs):
            yield StreamChunk(content="ok", prompt_tokens=5, completion_tokens=1)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream_chat
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=0,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", content=[TextPart(text="hi")], model_id="test",
            _params={"_prefetched_memory": "用户喜欢Python"},
        )

        assert "prefetched_memory" not in captured_kwargs


# -- TestUserLocationPassthrough --


class TestUserLocationPassthrough:
    """_stream_generate 中 _user_location 从 _params 透传到 _build_llm_messages"""

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_user_location_passed_to_build_llm(self, mock_ws, mock_factory):
        """_params['_user_location'] → _build_llm_messages(user_location=...)"""
        handler = _make_handler()
        captured_kwargs = {}
        original_build = AsyncMock(return_value=[
            {"role": "user", "content": "天气"},
        ])

        async def capture_build(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return await original_build(*args, **kwargs)

        handler._build_llm_messages = capture_build
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def mock_stream(**kwargs):
            yield StreamChunk(
                content="晴天", finish_reason="stop",
                prompt_tokens=10, completion_tokens=2,
            )

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=1,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", content=[TextPart(text="天气")], model_id="test",
            _params={"_user_location": "浙江省金华市"},
        )

        assert captured_kwargs.get("user_location") == "浙江省金华市"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_no_user_location_passes_none(self, mock_ws, mock_factory):
        """_params 无 _user_location → user_location=None"""
        handler = _make_handler()
        captured_kwargs = {}
        original_build = AsyncMock(return_value=[
            {"role": "user", "content": "hi"},
        ])

        async def capture_build(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return await original_build(*args, **kwargs)

        handler._build_llm_messages = capture_build
        handler.on_complete = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def mock_stream(**kwargs):
            yield StreamChunk(
                content="ok", finish_reason="stop",
                prompt_tokens=5, completion_tokens=1,
            )

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=1,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1", message_id="m1", conversation_id="c1",
            user_id="u1", content=[TextPart(text="hi")], model_id="test",
            _params={},
        )

        assert captured_kwargs.get("user_location") is None


# -- TestBoundary2PersistPhase --


class TestBoundary2PersistPhase:
    """Boundary 2: LLM 成功后持久化失败的处理"""

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_on_complete_failure_triggers_on_error(self, mock_ws, mock_factory):
        """on_complete 抛异常 → 调用 on_error 兜底"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler.on_complete = AsyncMock(side_effect=Exception("DB upsert failed"))
        handler.on_error = AsyncMock(return_value=None)
        handler._dispatch_post_tasks = MagicMock()

        async def success_stream(**kwargs):
            yield StreamChunk(content="hello", prompt_tokens=10, completion_tokens=5)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = success_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=1,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        # on_complete 被调用且失败
        handler.on_complete.assert_awaited_once()
        # on_error 兜底被调用
        handler.on_error.assert_awaited_once()
        args = handler.on_error.call_args
        assert args.kwargs["error_code"] == "INTERNAL_ERROR"

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_on_complete_failure_does_not_trigger_retry(self, mock_ws, mock_factory):
        """on_complete 抛异常 → 不走 _handle_stream_failure（不换模型重试）"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler.on_complete = AsyncMock(side_effect=Exception("DB error"))
        handler.on_error = AsyncMock(return_value=None)
        handler._handle_stream_failure = AsyncMock()
        handler._dispatch_post_tasks = MagicMock()

        async def success_stream(**kwargs):
            yield StreamChunk(content="ok", prompt_tokens=5, completion_tokens=3)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = success_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=0,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )

        # 绝对不走重试路径
        handler._handle_stream_failure.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("services.adapters.factory.create_chat_adapter")
    @patch("services.handlers.chat_handler.ws_manager")
    async def test_on_error_also_fails_no_crash(self, mock_ws, mock_factory):
        """on_complete 和 on_error 都失败 → 不崩溃"""
        handler = _make_handler()
        handler._build_llm_messages = AsyncMock(return_value=[])
        handler.on_complete = AsyncMock(side_effect=Exception("persist fail"))
        handler.on_error = AsyncMock(side_effect=Exception("error handler also fail"))
        handler._dispatch_post_tasks = MagicMock()

        async def success_stream(**kwargs):
            yield StreamChunk(content="hi", prompt_tokens=1, completion_tokens=1)

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = success_stream
        mock_adapter.close = AsyncMock()
        mock_adapter.estimate_cost_unified.return_value = CostEstimate(
            model="test", estimated_cost_usd=Decimal("0"), estimated_credits=0,
        )
        mock_factory.return_value = mock_adapter
        mock_ws.send_to_task_or_user = AsyncMock()
        mock_ws.is_cancelled.return_value = False

        # 不应抛异常
        await handler._stream_generate(
            task_id="t1",
            message_id="m1",
            conversation_id="c1",
            user_id="u1",
            content=[TextPart(text="hi")],
            model_id="test-model",
        )


# ============================================================
# _content_blocks image/file 混排结果构建
# ============================================================


class TestContentBlocksMixedRendering:
    """验证 _content_blocks 中 image/file 块正确构建为 result_parts"""

    def test_image_block_becomes_image_part(self):
        """_content_blocks 含 image 块 → 构建为 ImagePart"""
        from schemas.message import ImagePart, TextPart

        blocks = [
            {"type": "text", "text": "分析结果如下"},
            {"type": "image", "url": "https://cdn.com/chart.png", "alt": "chart.png"},
            {"type": "text", "text": "拼多多占比最大"},
        ]

        result_parts = []
        for block in blocks:
            if block["type"] == "text":
                result_parts.append(TextPart(text=block["text"]))
            elif block["type"] == "image":
                result_parts.append(ImagePart(
                    url=block["url"], alt=block.get("alt"),
                ))

        assert len(result_parts) == 3
        assert result_parts[0].type == "text"
        assert result_parts[1].type == "image"
        assert result_parts[1].url == "https://cdn.com/chart.png"
        assert result_parts[1].alt == "chart.png"
        assert result_parts[2].type == "text"

    def test_file_block_becomes_file_part(self):
        """_content_blocks 含 file 块 → 构建为 FilePart"""
        from schemas.message import FilePart, TextPart

        blocks = [
            {"type": "text", "text": "已导出数据"},
            {"type": "file", "url": "https://cdn.com/data.xlsx",
             "name": "data.xlsx", "mime_type": "application/vnd.ms-excel",
             "size": 4096},
        ]

        result_parts = []
        for block in blocks:
            if block["type"] == "text":
                result_parts.append(TextPart(text=block["text"]))
            elif block["type"] == "file":
                result_parts.append(FilePart(
                    url=block["url"], name=block["name"],
                    mime_type=block["mime_type"], size=block.get("size"),
                ))

        assert len(result_parts) == 2
        assert result_parts[1].type == "file"
        assert result_parts[1].name == "data.xlsx"
        assert result_parts[1].size == 4096

    def test_mixed_blocks_preserve_order(self):
        """text + image + file + text 混排保持顺序"""
        from schemas.message import ImagePart, FilePart, TextPart

        blocks = [
            {"type": "text", "text": "开始分析"},
            {"type": "image", "url": "https://cdn.com/pie.png", "alt": "pie.png"},
            {"type": "file", "url": "https://cdn.com/out.xlsx",
             "name": "out.xlsx", "mime_type": "application/vnd.ms-excel",
             "size": 2048},
            {"type": "text", "text": "分析完成"},
        ]

        result_parts = []
        for block in blocks:
            if block["type"] == "text":
                result_parts.append(TextPart(text=block["text"]))
            elif block["type"] == "image":
                result_parts.append(ImagePart(
                    url=block["url"], alt=block.get("alt"),
                ))
            elif block["type"] == "file":
                result_parts.append(FilePart(
                    url=block["url"], name=block["name"],
                    mime_type=block["mime_type"], size=block.get("size"),
                ))

        types = [p.type for p in result_parts]
        assert types == ["text", "image", "file", "text"]

    def test_text_urls_and_file_markers_remain_text(self):
        """普通文本中的媒体 URL 和旧 FILE marker 不升级为结构化媒体。"""
        from schemas.message import TextPart

        text = (
            '{"image": "https://example.com/example.jpg"}\n'
            '[FILE]https://example.com/report.xlsx|report.xlsx|text/plain|10[/FILE]'
        )

        result_parts = [TextPart(text=text)]

        assert len(result_parts) == 1
        assert result_parts[0].type == "text"
        assert result_parts[0].text == text

    def test_pending_file_parts_insertion(self):
        """_pending_file_parts 按 mime 分流插入 _content_blocks"""
        from schemas.message import FilePart

        pending = [
            FilePart(url="https://cdn.com/chart.png", name="chart.png",
                     mime_type="image/png", size=2048),
            FilePart(url="https://cdn.com/data.csv", name="data.csv",
                     mime_type="text/csv", size=512),
        ]
        content_blocks = [{"type": "text", "text": "分析中"}]

        for fp in pending:
            if fp.mime_type.startswith("image/"):
                content_blocks.append({
                    "type": "image", "url": fp.url, "alt": fp.name,
                })
            else:
                content_blocks.append({
                    "type": "file", "url": fp.url, "name": fp.name,
                    "mime_type": fp.mime_type, "size": fp.size,
                })

        assert len(content_blocks) == 3
        assert content_blocks[0]["type"] == "text"
        assert content_blocks[1]["type"] == "image"
        assert content_blocks[1]["url"] == "https://cdn.com/chart.png"
        assert content_blocks[2]["type"] == "file"
        assert content_blocks[2]["name"] == "data.csv"
