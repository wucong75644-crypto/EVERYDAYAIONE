"""ChatGenerateMixin.generate_complete 单元测试"""

import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from schemas.message import ContentPart, ImagePart, TextPart, VideoPart
from services.handlers.chat.public_output import CONTRACT, OPEN
from tests.prompt_builder_test_utils import isolated_parallel_fetch


@pytest.fixture(autouse=True)
def isolate_prompt_builder(monkeypatch):
    from services.prompt_builder.builder import PromptBuilder
    monkeypatch.setattr(PromptBuilder, "_parallel_fetch", isolated_parallel_fetch)


def _make_handler():
    """创建带 mock db 的 ChatHandler 实例"""
    from services.handlers.chat_handler import ChatHandler
    h = ChatHandler(db=MagicMock())
    h.org_id = "test_org"
    return h


@dataclass
class MockChunk:
    content: Optional[str] = None
    thinking_content: Optional[str] = None
    tool_calls: Optional[list] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    credits_consumed: Optional[int] = None
    finish_reason: Optional[str] = None


class TestGenerateCompleteBasic:
    """generate_complete 基本行为"""

    @pytest.mark.asyncio
    async def test_returns_text_part_on_simple_chat(self):
        """无工具调用 → 返回 TextPart"""
        handler = _make_handler()

        async def mock_stream(*args, **kwargs):
            assert kwargs["messages"][-1]["content"] == CONTRACT
            yield MockChunk(content=OPEN + "\n你好，有什么可以帮你？")

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="你好"):
            gen_result = await handler.generate_complete(
                content=[TextPart(text="你好")],
                user_id="u1",
                conversation_id="c1",
            )

        result = gen_result.parts
        assert len(result) >= 1
        assert any(isinstance(p, TextPart) for p in result)
        text = next(p for p in result if isinstance(p, TextPart))
        assert "你好" in text.text

    @pytest.mark.asyncio
    async def test_returns_error_text_on_exception(self):
        """adapter 异常 → 返回错误提示 TextPart"""
        handler = _make_handler()

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = MagicMock(side_effect=RuntimeError("API down"))
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="test"):
            gen_result = await handler.generate_complete(
                content=[TextPart(text="test")],
                user_id="u1",
                conversation_id="c1",
            )

        result = gen_result.parts
        assert len(result) == 1
        assert isinstance(result[0], TextPart)
        assert "问题" in result[0].text

    @pytest.mark.asyncio
    async def test_preserves_image_url_as_text(self):
        """普通回复中的图片 URL 保持文本，不推断为 ImagePart。"""
        handler = _make_handler()

        async def mock_stream(*args, **kwargs):
            assert kwargs["messages"][-1]["content"] == CONTRACT
            yield MockChunk(content=OPEN + "\n图片已生成：\nhttps://cdn.example.com/cat.png")

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="画猫"):
            gen_result = await handler.generate_complete(
                content=[TextPart(text="画猫")],
                user_id="u1",
                conversation_id="c1",
            )

        result = gen_result.parts
        assert len(result) == 1
        assert isinstance(result[0], TextPart)
        assert result[0].text == "图片已生成：\nhttps://cdn.example.com/cat.png"

    @pytest.mark.asyncio
    async def test_adapter_always_closed(self):
        """无论成功失败，adapter 都会关闭"""
        handler = _make_handler()

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = MagicMock(side_effect=RuntimeError("boom"))
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="test"):
            await handler.generate_complete(
                content=[TextPart(text="test")], user_id="u1", conversation_id="c1",
            )

        mock_adapter.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_uses_default_model_when_none(self):
        """model_id=None → 使用 DEFAULT_MODEL_ID"""
        handler = _make_handler()
        captured_model = None

        def capture_adapter(model_id, **kwargs):
            nonlocal captured_model
            captured_model = model_id
            adapter = MagicMock()

            async def mock_stream(*a, **kw):
                yield MockChunk(content="ok")
            adapter.stream_chat = mock_stream
            adapter.close = AsyncMock()
            return adapter

        with patch("services.adapters.factory.create_chat_adapter", side_effect=capture_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="test"):
            await handler.generate_complete(
                content=[TextPart(text="test")], user_id="u1", conversation_id="c1",
            )

        from services.adapters.factory import DEFAULT_MODEL_ID
        assert captured_model == DEFAULT_MODEL_ID

    @pytest.mark.asyncio
    async def test_simple_chat_has_text_content_block(self):
        """无工具调用 → content_blocks 包含最终文本块"""
        handler = _make_handler()

        async def mock_stream(*args, **kwargs):
            assert kwargs["messages"][-1]["content"] == CONTRACT
            yield MockChunk(content=OPEN + "\n回复内容")

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="test"):
            gen_result = await handler.generate_complete(
                content=[TextPart(text="test")], user_id="u1", conversation_id="c1",
            )

        assert len(gen_result.content_blocks) == 1
        assert gen_result.content_blocks[0]["type"] == "text"
        assert gen_result.content_blocks[0]["text"] == "回复内容"
        assert gen_result.tool_digest is None

    @pytest.mark.asyncio
    async def test_explicit_emit_image_is_returned_by_non_streaming_path(self, monkeypatch):
        """非流式工具循环消费 emit payload，不依赖文本 URL 扫描。"""
        from core.config import get_settings
        monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
        monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
        monkeypatch.setattr("services.tools.runtime_context._check_identity", lambda *_: (True, False))
        monkeypatch.setattr("services.tools.runtime_context._read_permissions", AsyncMock())
        handler = _make_handler()
        stream_calls = 0

        async def mock_stream(*args, **kwargs):
            nonlocal stream_calls
            stream_calls += 1
            if stream_calls == 1:
                from services.adapters.types import StreamChunk
                from services.model_tool_offer import sdk_offer
                assert "code_execute" in [t["function"]["name"] for t in kwargs["tools"]]
                sdk_offer(kwargs, "fixture")
                yield StreamChunk(tool_calls=[SimpleNamespace(
                    index=0,
                    id="call-1",
                    name="code_execute",
                    arguments_delta='{"code":"emit_image()","description":"画猫"}',
                )])
            else:
                yield MockChunk(content="图片已生成")

        async def mock_execute(*args, **kwargs):
            handler._pending_emit_payloads = [{
                "kind": "image",
                "url": "https://cdn.example.com/real.png",
                "name": "real.png",
            }]
            return [(
                {"id": "call-1", "name": "code_execute", "arguments": "{}"},
                "ok", False, "ok",
            )]

        mock_adapter = MagicMock()
        mock_adapter.stream_chat = mock_stream
        mock_adapter.close = AsyncMock()

        with patch("services.adapters.factory.create_chat_adapter", return_value=mock_adapter), \
             patch.object(handler, "_build_llm_messages", new_callable=AsyncMock, return_value=[]), \
             patch.object(handler, "_extract_text_content", return_value="画猫"), \
             patch.object(handler, "_execute_tool_calls", side_effect=mock_execute):
            gen_result = await handler.generate_complete(
                content=[TextPart(text="画猫")], user_id="u1", conversation_id="c1",
            )

        images = [part for part in gen_result.parts if isinstance(part, ImagePart)]
        assert [image.url for image in images] == ["https://cdn.example.com/real.png"]
        assert any(
            block.get("type") == "image" and block.get("url") == images[0].url
            for block in gen_result.content_blocks
        )


# ── unpack_tool_result ──


class TestUnpackToolResult:
    """unpack_tool_result 只返回 LLM 上下文内容"""

    def test_agent_result(self):
        """AgentResult → to_message_content()"""
        from services.handlers.chat_generate_mixin import unpack_tool_result
        from services.agent.agent_result import AgentResult

        ar = AgentResult(status="success", summary="订单统计：100笔")
        msg_content = unpack_tool_result(ar)
        assert isinstance(msg_content, list)  # to_message_content 返回 list

    def test_file_read_result(self):
        """FileReadResult → text"""
        from services.handlers.chat_generate_mixin import unpack_tool_result
        from schemas.multimodal import FileReadResult

        fr = FileReadResult(type="text", text="文件内容abc")
        msg_content = unpack_tool_result(fr)
        assert msg_content == "文件内容abc"

    def test_string_result(self):
        """纯字符串 → 原样返回"""
        from services.handlers.chat_generate_mixin import unpack_tool_result

        msg_content = unpack_tool_result("查询成功")
        assert msg_content == "查询成功"

    def test_string_not_truncated(self):
        """长字符串不截断"""
        from services.handlers.chat_generate_mixin import unpack_tool_result

        long_str = "a" * 600
        msg_content = unpack_tool_result(long_str)
        assert msg_content == long_str

    def test_unknown_type_fallback(self):
        """未知类型 → str() 兜底"""
        from services.handlers.chat_generate_mixin import unpack_tool_result

        msg_content = unpack_tool_result(12345)
        assert msg_content == "12345"


class TestExtractDisplayText:
    """extract_display_text 提取原始工具结果用于前端展示"""

    def test_agent_result(self):
        """AgentResult → summary 完整"""
        from services.handlers.chat_generate_mixin import extract_display_text
        from services.agent.agent_result import AgentResult

        ar = AgentResult(status="success", summary="订单统计：100笔")
        assert extract_display_text(ar) == "订单统计：100笔"

    def test_agent_result_long_not_truncated(self):
        """AgentResult 长 summary 不截断"""
        from services.handlers.chat_generate_mixin import extract_display_text
        from services.agent.agent_result import AgentResult

        long_summary = "x" * 5000
        ar = AgentResult(status="success", summary=long_summary)
        assert len(extract_display_text(ar)) == 5000

    def test_agent_result_none_summary(self):
        """AgentResult summary=None → 空字符串"""
        from services.handlers.chat_generate_mixin import extract_display_text
        from services.agent.agent_result import AgentResult

        ar = AgentResult(status="success", summary=None)
        assert extract_display_text(ar) == ""

    def test_file_read_result(self):
        """FileReadResult → text 完整"""
        from services.handlers.chat_generate_mixin import extract_display_text
        from schemas.multimodal import FileReadResult

        fr = FileReadResult(type="text", text="文件内容abc")
        assert extract_display_text(fr) == "文件内容abc"

    def test_string_result(self):
        """纯字符串 → 原样返回"""
        from services.handlers.chat_generate_mixin import extract_display_text

        assert extract_display_text("查询成功") == "查询成功"

    def test_unknown_type(self):
        """未知类型 → str()"""
        from services.handlers.chat_generate_mixin import extract_display_text

        assert extract_display_text(12345) == "12345"
