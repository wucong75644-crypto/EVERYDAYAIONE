"""Website long turns: post-compaction wire projections, with synthetic inputs only."""
import copy
import json
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat.tool_loop import compact_tool_context
from services.handlers.context_compressor import estimate_tokens
from services.handlers.context_compressor.summary import compact_loop_with_summary
from tests.test_long_summary_guard import batch


@pytest.fixture
def no_paid(monkeypatch):
    model = AsyncMock(side_effect=AssertionError("unexpected upstream"))
    monkeypatch.setattr("services.context_summarizer._call_summary_model", model)
    monkeypatch.setattr("core.redis.RedisClient.get_client", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr("services.handlers.context_compressor.summary_guard._local", {})
    yield
    model.assert_not_awaited()


def base():
    return [{"role": "system", "content": "policy"},
            {"role": "user", "content": "old"},
            {"role": "system", "content": "[工具循环摘要] original system"},
            {"role": "assistant", "content": "unchanged answer"},
            {"role": "user", "content": "do not repeat the paid order"}]


async def step(messages, i):
    await compact_tool_context(messages=messages, turn=i+1, conversation_source="web",
                               summary_scope=("o", "u", "conversation"))


@pytest.mark.parametrize("cycles", [100, 200])
async def test_repeated_summary_slot(cycles, monkeypatch, no_paid):
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "keep pending")
    messages = base()
    total = mutations = events = 0
    previous = []
    for i in range(cycles):
        messages.extend(batch(i))
        before = estimate_tokens(messages)
        await step(messages, i)
        events += estimate_tokens(messages) < before
        wire = json.loads(json.dumps(messages))
        assert wire[:5] == base()
        assert wire[-4 if i else -2:] == (batch(i-1) if i else []) + batch(i)
        if len(wire) > 5 and wire[5]["role"] == "system":
            assert wire[5] == {"role": "system", "content": "[工具循环摘要] keep pending"}
            assert sum(m["role"] == "system" for m in wire) == 3
            mutations += wire[5] != previous
            previous = wire[5]
        total += estimate_tokens(wire)
    assert mutations == 1 and 1 < events <= cycles // 6
    assert messages[6]["tool_calls"][0]["id"] == messages[7]["tool_call_id"] == "9"
    assert messages[7]["content"].startswith("[已归档]")
    assert total < cycles * 81000


async def test_unique_segments_capped_before_new_model_call(monkeypatch, no_paid):
    summaries = iter([f"state-{i}" for i in range(8)])
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: next(summaries, None))
    messages = base()
    for i in range(200):
        messages.extend(batch(i))
        await step(messages, i)
        if i == 55:
            messages = copy.deepcopy(messages)
    assert messages[:5] == base()
    assert messages[5]["content"] == "[工具循环摘要] " + "\n".join(f"state-{i}" for i in range(8))
    assert any(m["content"].startswith("[已归档]") for m in messages if m["role"] == "tool")
    assert messages[-4:] == batch(198) + batch(199)


async def test_boundaries_and_evidence(monkeypatch, no_paid):
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "first")
    messages = base() + batch(0) + batch(1) + batch(2)
    assert await compact_loop_with_summary(messages, 20000, website=True)
    messages.extend([{"role": "user", "content": "new instruction"}, *batch(3, "generate_image"),
                     *batch(4), *batch(5), *batch(6), *batch(7)])
    messages[-7]["_retain_receipt"] = True
    prefix = copy.deepcopy(messages[:-6])
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "second")
    assert await compact_loop_with_summary(messages, 20000, website=True)
    assert messages[:-5] == prefix
    assert messages[-5]["content"] == "[工具循环摘要] second"
    assert messages[-4:] == batch(6) + batch(7)
    messages.extend([{"role": "system", "content": "permissions changed"}, *batch(8), *batch(9), *batch(10)])
    saved = copy.deepcopy(messages)
    assert not await compact_loop_with_summary(messages, 20000, website=True)
    assert messages == saved


async def test_incomplete_batch_and_protected_tail_never_summarized(monkeypatch, no_paid):
    monkeypatch.setattr("services.handlers.session_memory.format_session_memory", lambda: "new")
    for kind in ("no-user", "missing", "archived", "paid", "control", "attachment", "user-tail"):
        messages = ([] if kind == "no-user" else base()) + batch(0) + batch(1) + batch(2)
        if kind == "missing":
            messages[-6]["tool_calls"].append({"id": "missing", "function": {"name": "query"}})
        elif kind == "archived":
            messages[-5]["content"] = "[已归档] outcome"
        elif kind == "paid":
            messages[-6]["tool_calls"][0]["function"]["name"] = "generate_video"
        elif kind == "control":
            messages[-5]["_managed_receipt"] = {"version": 1}
        elif kind == "attachment":
            messages[-5]["content"] = [{"type": "image_url", "image_url": {"asset_id": "test"}}]
        elif kind == "user-tail":
            messages.append({"role": "user", "content": "newer"})
        saved = copy.deepcopy(messages)
        assert not await compact_loop_with_summary(messages, 20000, website=True)
        assert messages == saved
