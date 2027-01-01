"""Exercise the production parallel fetch while isolating each data source."""
from unittest.mock import AsyncMock, patch

import pytest

from services.prompt_builder.builder import BuildInput, PromptBuilder


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", ["memory", "summary", "history"])
async def test_parallel_fetch_keeps_unaffected_context(failed):
    builder = PromptBuilder(BuildInput(
        user_id="test-user",
        org_id="test-org",
        conversation_id="test-thread",
        text_content="继续上次的工作",
        personal_context_allowed=True,
    ))
    history = [{"role": "user", "content": "上次的工作"}]
    sources = {
        "memory": AsyncMock(return_value=("记忆", "偏好")),
        "summary": AsyncMock(return_value="摘要"),
        "history": AsyncMock(return_value=history),
    }
    sources[failed].side_effect = RuntimeError(f"{failed} unavailable")
    with (
        patch("services.prompt_builder.session_memory_cache.get_session_memory",
              new=AsyncMock(return_value=None)),
        patch("services.prompt_builder.session_memory_cache.set_session_memory",
              new=AsyncMock()) as cache_write,
        patch("services.memory.memory_service_v2.MemoryServiceV2") as memory_service,
        patch("services.handlers.chat_context.summary_manager.get_context_summary",
              new=sources["summary"]),
        patch("services.handlers.chat_context.history_loader.build_context_messages",
              new=sources["history"]),
        patch("services.handlers.context_compressor.compress_messages_if_needed",
              new=AsyncMock(return_value=(history, False))) as compress,
    ):
        memory_service.return_value.build_memory_context = sources["memory"]
        actual = await builder._parallel_fetch()

    for source in sources.values():
        source.assert_awaited_once()
    assert actual == (
        None if failed == "memory" else "记忆",
        None if failed == "summary" else "摘要",
        [] if failed == "history" else history,
    )
    assert builder._persona_text == ("" if failed == "memory" else "偏好")
    if failed == "memory":
        cache_write.assert_not_awaited()
    else:
        cache_write.assert_awaited_once_with("test-thread", "记忆", "偏好", "test-org")
    if failed == "history":
        compress.assert_not_awaited()
    else:
        compress.assert_awaited_once_with(
            history, conv_source="web",
            summary_scope=("test-org", "test-user", "test-thread"),
        )
