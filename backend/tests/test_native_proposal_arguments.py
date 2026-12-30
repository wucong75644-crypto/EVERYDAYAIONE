"""Measure completed provider calls only, not chunks or new native contracts."""
import json

import pytest

from services.adapters.types import StreamChunk
from tests.test_content_objects import run_content_loop
from tests.test_model_directed_loop import case
from tests.test_tool_production_integration import setup


@pytest.mark.parametrize('bad_first', [True, False])
async def test_converted_call_decodes_once_per_version(monkeypatch, setup, bad_first):
    from unittest.mock import AsyncMock
    from services.adapters.types import ToolCallDelta
    from services.agent.web_search.contracts import SearchResponse
    from services.tools.catalog import build_tool_catalog
    from tests.test_tool_production_integration import ChatHarness
    from tests.test_discovery_reads import bind_workspace

    r, p, h, q = case()
    r.checkpoint_base.setdefault("_request_context_v1", {"requests": [], "input_message_id":str(r.task_bootstrap.input_message_id)})["image_reference_version"] = 1
    p.core_tools = [build_tool_catalog().require('web_search').to_schema()]
    harness = ChatHarness(h.db, org_id=None)
    harness._workspace_user_id = q.user_id
    bind_workspace(p, harness, q)
    h._execute_tool_calls = AsyncMock(wraps=harness._execute_tool_calls)
    search = AsyncMock(return_value=SearchResponse(answer='offline'))
    monkeypatch.setattr('services.agent.web_search.service.search_web', search)
    good = '{"query":"actor-ok"}'
    bad = '{"query":"actor-bad","query":"duplicate"}'
    native = json.dumps(json.loads(good))
    observed = {good: [], bad: [], native: []}
    loads = json.loads

    def observe(value, *args, **kwargs):
        # The next model round independently projects history after dispatch.
        if not search.await_count and isinstance(value, str) and value in observed:
            if kwargs.get('object_pairs_hook'):
                observed[value].append(value)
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
    search.assert_awaited_once()
    assert 'actor-ok' in str(search.await_args)
    assert observed == {good: [good], bad: [bad], native: [native]}


@pytest.mark.parametrize("field", ["arguments", "name", "id"])
def test_ordinary_change_invalidates_even_when_value_returns(monkeypatch, field):
    from services.tools.argument_validation import ProposalArguments, proposal_input, decode_tool_arguments

    call = dict(name='web_search', arguments='{"q":[1]}', id='a')
    original = dict(call)
    proposal = ProposalArguments([call])
    reads = []
    loads = json.loads

    def counted(raw, **kw):
        reads.append(raw)
        return loads(raw, **kw)

    monkeypatch.setattr(json, 'loads', counted)
    proposal_input(call, proposal)['q'].append(2)
    assert proposal_input(call, proposal) == {'q': [1]}
    assert len(reads) == 1
    decode_tool_arguments(call['arguments'], proposal=proposal, call=call)
    call[field] = '{}'
    proposal_input(call, proposal)
    call.update(original)
    decode_tool_arguments(call['arguments'], proposal=proposal, call=call)
    assert len(reads) == 4


def test_native_ordinary_read_cannot_make_duplicate_fields_valid():
    from services.tools.argument_validation import ProposalArguments, proposal_input, decode_tool_arguments

    call = dict(name='web_search', arguments='{"q":0,"q":1}', id='a')
    proposal = ProposalArguments(())
    proposal.bind_calls([call])
    assert proposal_input(call, proposal) == {'q': 1}
    with pytest.raises(ValueError, match='重复字段'):
        decode_tool_arguments(call['arguments'], proposal=proposal, call=call)
    with pytest.raises(ValueError, match='重复字段'):
        proposal_input(call, proposal)


def test_deep_ordinary_copy_and_strict_rejection():
    from services.tools.argument_validation import ProposalArguments, proposal_input, decode_tool_arguments

    raw = '{"q":' + '[' * 580 + '0' + ']' * 580 + '}'
    call = dict(id='deep', name='web_search', arguments=raw)
    proposal = ProposalArguments([call])
    proposal_input(call, proposal)['q'].clear()
    assert len(proposal_input(call, proposal)['q']) == 1
    with pytest.raises(RecursionError):
        decode_tool_arguments(raw, proposal=proposal, call=call)
    with pytest.raises(RecursionError):
        proposal_input(call, proposal)


def test_declaration_checks_current_text_even_after_await(monkeypatch):
    from services.handlers.chat.execution_engine import _assistant_tool_message
    from services.task_execution import pending_batch
    from services.tools.argument_validation import ProposalArguments, decode_tool_arguments

    runtime, prepared, _, request = case()
    call = dict(id='a', name='web_search', arguments='{"query":"before"}')
    proposal = ProposalArguments([call])
    decode_tool_arguments(call['arguments'], proposal=proposal, call=call)
    messages = [_assistant_tool_message('', [call])]
    monkeypatch.setattr(pending_batch, 'matches_proposal', lambda *args: args[-1] == {'query':'before'})
    def changed():
        return pending_batch.changed_declarations(
            runtime, request, prepared.execution_context, messages, [call], proposal_arguments=proposal)
    assert not changed()
    messages[0]['tool_calls'][0]['function']['arguments'] = '{"query":"after"}'
    assert changed() == {'a'}


async def test_new_native_save_version_shares_one_ordinary_read(monkeypatch):
    from tests.test_content_objects import model_save_chunk
    runtime, prepared, handler, request = case()
    chunk = model_save_chunk({'title': '原稿', 'items': [
        {'title': '标题', 'blocks': [{'title': '段落', 'text': '原生保存单独读取。'}]}]})
    native = chunk.tool_calls[0].arguments_delta
    chunk.tool_calls[0].arguments_delta += '  '
    reads = []
    loads = json.loads

    def observed(value, **kwargs):
        if value == native:
            reads.append(bool(kwargs.get('object_pairs_hook')))
        return loads(value, **kwargs)

    async def stream(**kwargs):
        yield chunk
        yield StreamChunk(finish_reason='stop')

    monkeypatch.setattr(json, 'loads', observed)
    _, blocks, _ = await run_content_loop(runtime, prepared, handler, request, stream)
    assert any('原生保存单独读取。' in b.get('text', '') for b in blocks)
    assert reads == [False]
