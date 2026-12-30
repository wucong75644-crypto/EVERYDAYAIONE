"""Measure completed provider calls only, not chunks or new native contracts."""
import json

import pytest

from services.adapters.types import StreamChunk
from tests.test_content_objects import model_save_chunk, run_content_loop
from tests.test_model_directed_loop import case
from tests.test_tool_production_integration import setup


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix', ['', '  '])
async def test_saved_draft_one_strict_wire_decode(monkeypatch, suffix):
    runtime, prepared, handler, request = case()
    draft = {'title': '设计', 'items': [{'title': '原稿', 'blocks': [{'title': '要求', 'text': '保留图像版本。'}]}]}
    chunk = model_save_chunk(draft)
    # Distinguish provider wire bytes from the host's reserialized NativeToolCall.
    raw = chunk.tool_calls[0].arguments_delta + suffix
    chunk.tool_calls[0].arguments_delta = raw
    loads = json.loads
    from services.agent.observability import model_request
    record = model_request.record_response
    wire, parsed = [], []

    def recorded(runtime, model_round, finish_reason, calls, **kwargs):
        wire.extend(call['arguments'] for call in calls)
        return record(runtime, model_round, finish_reason, calls, **kwargs)

    def observe(value, *args, **kwargs):
        if value == raw.rstrip() or value == raw:
            parsed.append((value, bool(kwargs.get('object_pairs_hook'))))
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(model_request, 'record_response', recorded)

    async def stream(**kwargs):
        yield chunk
        yield StreamChunk(finish_reason='stop')

    monkeypatch.setattr(json, 'loads', observe)
    _, blocks, _ = await run_content_loop(runtime, prepared, handler, request, stream)
    assert wire == [raw]
    assert [strict for text, strict in parsed if text is wire[0]] == [True]
    # Re-serialized host arguments may be byte-identical. They must not inherit
    # the provider's parse or be treated as the original sampled object.
    native = [strict for text, strict in parsed if text is not wire[0]]
    assert native and not any(native)
    assert any('保留图像版本。' in b.get('text', '') for b in blocks)
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('bad_first', [True, False])
async def test_real_actor_mixed_batch(monkeypatch, setup, bad_first):
    from unittest.mock import AsyncMock
    from services.adapters.types import ToolCallDelta
    from services.agent.web_search.contracts import SearchResponse
    from services.tools.catalog import build_tool_catalog
    from tests.test_tool_production_integration import ChatHarness
    from tests.test_discovery_reads import bind_workspace

    r, p, h, q = case()
    p.core_tools = [build_tool_catalog().require('web_search').to_schema()]
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    search = AsyncMock(return_value=SearchResponse(answer='offline'))
    monkeypatch.setattr('services.agent.web_search.service.search_web', search)
    good = '{"query":"actor-ok"}'
    bad = '{"query":"actor-bad","query":"duplicate"}'
    observed = {good: [], bad: []}
    loads = json.loads

    def observe(value, *args, **kwargs):
        if isinstance(value, str) and value in observed:
            import traceback
            observed[value].append((bool(kwargs.get('object_pairs_hook')), [f.name for f in traceback.extract_stack(limit=6)]))
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', observe)
    sampled = False

    async def stream(**kwargs):
        nonlocal sampled
        if sampled:
            yield StreamChunk(content='done', finish_reason='stop')
            return
        sampled = True
        # Provider IDs collide. Actor IDs distinguish these calls by stream index.
        yield StreamChunk(tool_calls=[ToolCallDelta(index=i, id='same', name='web_search', arguments_delta=raw)
                                     for i, raw in enumerate([bad, good] if bad_first else [good, bad])])
        yield StreamChunk(finish_reason='tool_calls')

    await run_content_loop(r, p, h, q, stream)
    print(observed)
    search.assert_awaited_once()
    assert 'actor-ok' in str(search.await_args)
    assert all([strict for strict, _ in events] == [True] for events in observed.values())


async def test_deep_save_has_no_dispatch_or_uncaught_decode(monkeypatch):
    runtime, prepared, handler, request = case()
    chunk = model_save_chunk({})
    chunk.tool_calls[0].arguments_delta = '{"document":' + '[' * 1500 + '0' + ']' * 1500 + '}'
    sent = False

    async def stream(**kwargs):
        nonlocal sent
        if sent:
            yield StreamChunk(content='结束', finish_reason='stop')
            return
        sent = True
        yield chunk
        yield StreamChunk(finish_reason='tool_calls')

    await run_content_loop(runtime, prepared, handler, request, stream)
    handler._execute_tool_calls.assert_not_awaited()
    assert runtime.checkpoint_base['_model_responses_v1'][0]['calls'][0]['json_valid'] is False


@pytest.mark.parametrize('bad_first', [True, False])
async def test_deep_discovery_keeps_valid_sibling(monkeypatch, bad_first):
    from services.handlers.chat.content_tools import DISCOVER
    from tests.test_discovery_reads import mixed
    from tests.test_model_directed_loop import call, execute

    runtime, prepared, handler, request = mixed(monkeypatch)
    bad = dict(id='deep', name=DISCOVER, arguments='{"query":' + '[' * 600 + '0' + ']' * 600 + '}')
    good = call('web_search', {'query': 'offline'}, 'good')
    await execute(runtime, prepared, handler, request, [bad, good] if bad_first else [good, bad])
    handler._execute_tool_calls.assert_awaited_once()
    assert handler._execute_tool_calls.await_args.args[0] == [good]
    receipts = {m['tool_call_id']: m['content'] for m in prepared.messages if m['role'] == 'tool'}
    assert set(receipts) == {'deep', 'good'}
    error = json.loads(receipts['deep'])
    assert not error['ok'] and error['code'] == 'CHAT_CONTENT_ARGUMENTS_INVALID'
