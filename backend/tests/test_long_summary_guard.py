"""No upstream transport. Simulate long runs and independent Redis workers."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from services import context_summarizer
from services.handlers.chat.tool_loop import compact_tool_context
from services.handlers.context_compressor import enforce_budget, estimate_tokens
from services.handlers.context_compressor import summary_guard as guard
from tests.test_xl_cache_policy import isolated  # noqa: F401


@pytest.fixture(autouse=True)
def local(monkeypatch):
    monkeypatch.setattr(guard, "_local", {})


async def test_distinct_model_only(monkeypatch):
    call = AsyncMock(return_value=None)
    monkeypatch.setattr(context_summarizer, "_call_summary_model", call)
    monkeypatch.setattr(context_summarizer.settings, "context_summary_model", "qwen3.8-flash")
    monkeypatch.setattr(context_summarizer.settings, "context_summary_fallback_model", "qwen3.5-flash")
    assert await context_summarizer.first_summary("synthetic") is None
    call.assert_awaited_once_with("qwen3.8-flash", "synthetic")


async def test_same_scope_cooldown_between_workers(isolated):
    scope = ("o", "actor", "conversation")
    call = AsyncMock(return_value=None)
    async def run(actor=scope):
        return await guard.guarded_summary(actor, "loop", call)

    await asyncio.gather(*(run() for _ in range(20)))
    call.assert_awaited_once()
    guard._local.clear()
    await run()
    call.assert_awaited_once()
    key, = await isolated.keys("website:summary:*")
    assert "actor" not in key and 58 <= await isolated.ttl(key) <= 60
    assert await isolated.get(key) == "cooldown"
    await run(("o", "second", "conversation"))
    assert call.await_count == 2


async def test_unavailable_redis_and_unscoped_never_pay(monkeypatch):
    connect = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr("core.redis.RedisClient.get_client", connect)
    call = AsyncMock()
    for scope in [None, ("o", None, "conv"), ("o", "actor", "c"), ("o", "actor", "c")]:
        assert await guard.guarded_summary(scope, "loop", call) is None
    connect.assert_awaited_once()
    call.assert_not_awaited()


def batch(i, name="query"):
    return [{"role": "assistant", "tool_calls": [
        {"id": str(i), "function": {"name": name, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": str(i), "content": "x" * 32000}]


@pytest.mark.parametrize("rounds", [100, 200])
async def test_long_task_low_water(rounds, monkeypatch):
    call = AsyncMock(return_value=None)
    monkeypatch.setattr(context_summarizer, "_call_summary_model", call)
    monkeypatch.setattr("core.redis.RedisClient.get_client", AsyncMock(return_value=AsyncMock()))
    messages = [{"role": "user", "content": "current goal"}]
    events = total = 0
    for i in range(rounds):
        messages.extend(batch(i))
        before = estimate_tokens(messages)
        await compact_tool_context(messages=messages, turn=i+1, conversation_source="web",
                                   summary_scope=("o", "actor", "conversation"))
        after = estimate_tokens(messages)
        total += after
        if after < before:
            events += 1
            assert before > 140000 and after <= 60100
        assert messages[-1]["content"] == "x" * 32000
        assert messages[0]["content"] == "current goal"
        assert len(messages) == 1 + (i + 1) * 2
    assert total < rounds * 100000
    assert 0 < events < rounds / 5
    assert messages[2]["content"].startswith("[已归档]")
    call.assert_awaited_once()


def test_latest_instruction_and_paid_receipts_survive():
    messages = [{"role": "user", "content": "current goal"}, *batch(0, "generate_image"),
                *batch(1, "generate_video"), *batch(2), *batch(3), *batch(4)]
    messages[6]["_retain_receipt"] = True
    enforce_budget(messages, 10)
    assert messages[0]["content"] == "current goal"
    assert all(messages[i]["content"] == "x" * 32000 for i in (2, 4, 6))

@pytest.mark.parametrize("rounds", [100, 200])
async def test_prebuilt_summary_precedes_archive(rounds, monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(context_summarizer, "_call_summary_model", call)
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "retained state")
    messages = [{"role": "user", "content": "goal"}]
    total = 0
    for i in range(rounds):
        messages.extend(batch(i))
        await compact_tool_context(messages=messages, turn=i+1, conversation_source="web",
                                   summary_scope=("o", "actor", "conversation"))
        total += estimate_tokens(messages)
        assert messages[-1]["content"] == "x" * 32000
    assert total < rounds * 81000
    assert any("retained state" in str(m["content"]) for m in messages)
    call.assert_not_awaited()
