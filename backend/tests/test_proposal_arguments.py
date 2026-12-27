"""Strict decoding is local to one exact, unmodified proposal."""
import json
from unittest.mock import patch

import pytest

from services.tools.argument_validation import (
    ProposalArguments, ToolArgumentValidationError, batch_fingerprint,
    decode_tool_arguments, parse_model_image_arguments,
)
from services.tools.model_contracts import ModelArgumentError, decode_model_arguments


def test_original_and_nested_isolation():
    raw = '{"expected_revision":1,"x":[{"field":["a"]}]}'
    call = dict(name="file_analyze", id="same", arguments=raw)
    audit = json.dumps(call)
    proposal = ProposalArguments([call])
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        batch_fingerprint([call], revision_fences={"file_analyze"}, proposal=proposal)
        args = decode_model_arguments(call["name"], raw, call=call, proposal=proposal)
        args["x"][0]["field"].append("b")
        fingerprint = batch_fingerprint([call], proposal=proposal)
        original = decode_tool_arguments(raw, call=call, proposal=proposal)
        assert loads.call_count == 1
    assert original == json.loads(raw)
    assert json.dumps(call) == audit
    assert fingerprint == batch_fingerprint([call])


@pytest.mark.parametrize('raw', ['{"中文":[}', '{"x":0,"x":1}', '{"x":[1e999]}', 'null'])
def test_same_failure_new_diagnostics(raw):
    call = dict(name='file_analyze', arguments=raw)
    proposal = ProposalArguments([call])
    with pytest.raises(ModelArgumentError) as direct:
        decode_model_arguments(call["name"], raw)
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        batch_fingerprint([call], proposal=proposal)
        for _ in range(2):
            with pytest.raises(ModelArgumentError) as replay:
                decode_model_arguments(call["name"], raw, proposal=proposal, call=call)
            assert str(replay.value) == str(direct.value)
            assert replay.value.__cause__ is not direct.value.__cause__
        assert loads.call_count == 1


def test_separate_sources_recovery_and_opaque_input():
    raw = '{"q":"a"}'
    call = dict(name='file_search', id='same', arguments=raw)
    other = dict(call)
    proposal = ProposalArguments([call, other])
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        for current in [call, other, dict(call)]:
            decode_tool_arguments(raw, call=current, proposal=proposal)
        decode_tool_arguments(raw, call=call, proposal=ProposalArguments([call]))
        decode_tool_arguments(raw)
        decode_tool_arguments(raw, call=call, proposal={'parsed': {'q': 2}})
        decode_model_arguments(call['name'], raw, strict=False, proposal=proposal, call=call)
        assert loads.call_count == 7
        for changed in [' ' + raw, '{"q":"b"}', raw]:
            call['arguments'] = changed
            assert decode_tool_arguments(changed, call=call, proposal=proposal)['q'] in ('a', 'b')
        assert loads.call_count == 10
        for _ in range(2):
            proposal.reset([call])
            batch_fingerprint([call], proposal=proposal)
            batch_fingerprint([call], proposal=proposal)
        assert loads.call_count == 12


def test_image_rejection_contract():
    from services.tools import build_legacy_catalog
    spec = build_legacy_catalog().require("generate_image")
    call = dict(name='generate_image', arguments='{"a":1,"a":0}')
    proposal = ProposalArguments([call])
    with pytest.raises(ToolArgumentValidationError) as direct:
        parse_model_image_arguments(spec, call["arguments"])
    batch_fingerprint([call], proposal=proposal)
    with pytest.raises(ToolArgumentValidationError) as repeated:
        parse_model_image_arguments(spec, call["arguments"], proposal=proposal, call=call)
    assert str(direct.value) == str(repeated.value)


@pytest.mark.parametrize('raw', ['{"私密":[}', '{"a":' + '[' * 2000 + '0' + ']' * 2000 + '}'])
def test_observation_reuses_strict_error_without_persisting_payload(raw):
    import hashlib
    from types import SimpleNamespace
    from services.agent.observability.model_request import record_response

    runtime = SimpleNamespace(checkpoint_base={})
    call = dict(name='file_search', arguments=raw)
    proposal = ProposalArguments([call])
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        record_response(runtime, 1, 'tool_calls', [call], proposal_arguments=proposal)
        batch_fingerprint([call], proposal=proposal)
        with pytest.raises(ModelArgumentError):
            decode_model_arguments(call['name'], raw, proposal=proposal, call=call)
        assert loads.call_count == 1
    row = runtime.checkpoint_base['_model_responses_v1'][0]['calls'][0]
    expected = dict(name=call['name'], argument_bytes=len(raw.encode()), json_valid=False,
                    argument_sha256=hashlib.sha256(raw.encode()).hexdigest())
    if '私密' in raw:
        expected['character_offset'] = raw.index('}')
    assert row == expected


@pytest.mark.asyncio
async def test_save_checkpoint_uses_original_call_but_persists_only_wire():
    from services.handlers.chat.content_stream import PromptPreview
    from services.handlers.chat.execution_engine import _build_replay_context
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.agent.observability.model_request import record_response
    from services.task_execution import content_objects as co, content_delivery as delivery
    from tests.test_prompt_items_delivery import prompt_case, delivery_document, TEXTS

    runtime, prepared, _, request = await prompt_case()
    runtime._content_delivery_request = request
    blocks = []
    raw = json.dumps({'document': delivery_document(TEXTS[:2])})
    call = dict(id='source', name=co.SAVE, arguments=raw)
    await PromptPreview(runtime).update({0: dict(call)}, blocks, CollectingExecutionSink(), force=True)
    proposal = ProposalArguments(())
    proposal.reset([call])
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        record_response(runtime, 0, 'tool_calls', [call], proposal_arguments=proposal)
        await delivery.stage_response(runtime, request, prepared, blocks, 0, 0, '', [call], 'tool_calls',
                                      _build_replay_context, proposal_arguments=proposal)
        batch_fingerprint([call], proposal=proposal)
        assert sum(c.args == (raw,) and 'object_pairs_hook' in c.kwargs for c in loads.call_args_list) == 1
    assert runtime.checkpoint_base[delivery.KEY]['calls'] == [dict(id='source', name=co.SAVE, arguments=raw)]


def test_proposal_input_is_not_a_new_validation_boundary():
    from services.tools.argument_validation import proposal_input

    raw = '{"q":0,"q":1}'
    call = dict(id='source', name='web_search', arguments=raw)
    proposal = ProposalArguments([call])
    assert proposal_input(call, proposal) == {'q': 1}
    batch_fingerprint([call], proposal=proposal)
    with pytest.raises(ValueError, match='重复字段'):
        proposal_input(call, proposal)
    assert proposal_input(dict(call), proposal) == {'q': 1}
    call['arguments'] = '{"q":2}'
    assert proposal_input(call, proposal) == {'q': 2}


@pytest.mark.asyncio
async def test_observed_input_is_shared_across_proof_and_content_reads():
    from services.task_execution import pending_batch, content_source, direct_loop
    from services.agent.observability.model_request import record_response
    from tests.test_model_directed_loop import case

    runtime, _, _, request = case()
    runtime.chat_input_facts = True
    raw = '{"query":"a"}'
    call = dict(id='source', name='web_search', arguments=raw)
    calls = [call]
    proposal = ProposalArguments(calls)
    offers = {'web_search': {'parameters': {'type': 'object'}}}
    with (patch.object(pending_batch, '_scope', return_value=['test']),
          patch.object(pending_batch, 'proposal_digest', return_value='proof') as proof,
          patch.object(json, 'loads', wraps=json.loads) as loads):
        record_response(runtime, 0, 'tool_calls', calls, proposal_arguments=proposal)
        rows = pending_batch.sampled_proposals(runtime, request, calls, 'rev', offers, proposal_arguments=proposal)
        pending_batch.record_proposals(runtime, request, calls, offers, proposal_arguments=proposal)
        assert rows['source']['row']['args'] == proof.call_args.args[-1] == {'query': 'a'}
        assert not await content_source.prepare_calls(runtime, request, calls, proposal_arguments=proposal)
        assert content_source.call_state(runtime, call, proposal_arguments=proposal) is runtime.task_execution_state
        assert direct_loop.content_references(calls, proposal_arguments=proposal) == {}
        assert sum(c.args == (raw,) for c in loads.call_args_list) == 1


def test_plan_guard_and_staging_validate_separately_and_decode_once():
    from services.task_execution.direct_loop import plan_guard_calls, stage_plan_calls, WorkingPlanUpdate
    from tests.test_model_directed_loop import case

    runtime, prepared, _, _ = case()
    raw = '{"steps":[{"step":"check","status":"pending"}]}'
    calls = [dict(id='plan', name='update_task_plan', arguments=raw)]
    proposal = ProposalArguments(calls)
    with (patch.object(json, 'loads', wraps=json.loads) as loads,
          patch.object(WorkingPlanUpdate, 'model_validate', wraps=WorkingPlanUpdate.model_validate) as validate):
        assert plan_guard_calls(calls, proposal_arguments=proposal) == calls
        stage_plan_calls(runtime, prepared, [], calls, {}, proposal_arguments=proposal)
        assert validate.call_count == 2
        assert sum(c.args == (raw,) for c in loads.call_args_list) == 1


@pytest.mark.asyncio
async def test_rejected_visible_body_reuses_live_proposal_only():
    from tests.test_save_parameter_repair import chunks
    from tests.test_content_objects import run_content_loop
    from tests.test_prompt_items_delivery import prompt_case, delivery_document, TEXTS
    from services.task_execution import save_parameter_repair as repair

    runtime, prepared, handler, request = await prompt_case()
    document = delivery_document(TEXTS[:2])
    document['items'][0]['title'] = ''
    raw = json.dumps({'document': document}, ensure_ascii=False)

    async def model(**kwargs):
        for chunk in chunks({'document': document}):
            yield chunk

    with patch.object(json, 'loads', wraps=json.loads) as loads:
        await run_content_loop(runtime, prepared, handler, request, model)
        assert repair.read(runtime, request)['status'] == 'blocked'
        assert sum(c.args == (raw,) and 'object_pairs_hook' in c.kwargs for c in loads.call_args_list) == 1


@pytest.mark.parametrize('raw', ['{"document":{"title":"bad",}}', '{"document":{"items":[{"body":"旧正文"}]}}'])
def test_staged_copy_reuse_excludes_reloaded_changed_and_new_proposals(raw):
    import copy
    from contextlib import suppress

    call = dict(name='save_task_text', id='same', arguments=raw)
    staged = copy.deepcopy(call)
    proposal = ProposalArguments([call])
    with patch.object(json, 'loads', wraps=json.loads) as loads:
        batch_fingerprint([call], proposal=proposal)
        proposal.bind_staged_copy(call, staged)
        with suppress(json.JSONDecodeError):
            proposal.decode_staged(staged)
        assert loads.call_count == 1
        with suppress(json.JSONDecodeError):
            proposal.decode_staged(copy.deepcopy(staged))
        assert loads.call_count == 2
        staged['arguments'] = '{"changed":true}'
        assert proposal.decode_staged(staged) == {'changed': True}
        assert loads.call_count == 3
        staged['arguments'] = raw
        proposal.reset([call])
        with suppress(json.JSONDecodeError):
            proposal.decode_staged(staged)
        assert loads.call_count == 4
