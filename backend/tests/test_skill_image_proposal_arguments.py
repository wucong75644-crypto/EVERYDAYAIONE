"""One strict decode per original Skill or image proposal, never per ID."""
from collections import Counter
from unittest.mock import AsyncMock
import json

import pytest

from services.tools import argument_validation as av
from services.handlers.chat.image_argument_correction import _arguments
from tests.test_image_argument_correction import call, enabled, guard_for, run_actor
from tests.test_skill_runtime import state


@pytest.fixture
def parses(monkeypatch):
    actual = av._decode_strict
    seen = Counter()

    def count(raw):
        seen[raw] += 1
        return actual(raw)

    monkeypatch.setattr(av, '_decode_strict', count)
    return seen


async def test_actor_activation_rejection_and_correction(monkeypatch, enabled, parses):
    good = {"prompt": "  exact\n", "mode": "text_to_image", "resolution": "1K", "output_format": "png"}
    exe, _, _, totals, requests, source = await run_actor(monkeypatch, enabled, good, auto_skill=True)
    assert len(requests) == 3
    assert len(parses) == 3 and set(parses.values()) == {1}
    source.load.assert_awaited_once()
    exe.handler.assert_awaited_once_with('generate_image', good)
    assert totals.usage['image_argument_metrics']['corrected_calls'] == 1


async def test_feedback_uses_same_proposal_but_new_call_rechecks(monkeypatch, parses):
    skills = state()
    await skills.initialize()
    feedback = AsyncMock()
    monkeypatch.setattr('services.skills.recommendation_service.model_feedback', feedback)
    skills.recommendation_batch = object()
    raw = '{"skill_id":"report"}'
    current = dict(id='a', name='activate_skill', arguments=raw)
    proposal = av.ProposalArguments([current])
    skills.ordered_control_calls([current], proposal=proposal)
    assert (await skills.activate(raw, proposal=proposal, call=current))['ok']
    feedback.assert_awaited_once_with(skills, skills.directory['report'], True)
    assert parses[raw] == 1
    assert skills.staged().recommendation_batch is None
    skills._activation_request(raw, proposal=proposal, call=dict(current))
    skills._activation_request(raw)
    assert parses[raw] == 3
    current['arguments'] = '{"skill_id":"other"}'
    assert skills._activation_request(current['arguments'], proposal=proposal, call=current)['skill_id'] == 'other'


def test_corrected_prompt_uses_live_call_not_wire_map(enabled, parses):
    guard, _ = guard_for(enabled, {'prompt':'exact', 'format':'PNG'})
    assert guard.start_round(1)
    good = {'prompt':'exact', 'mode':'text_to_image', 'output_format':'png'}
    current = call(good, 'same')
    proposal = av.ProposalArguments([current])
    raw = current['arguments']
    _arguments(current, proposal)
    current['arguments'] = json.dumps({**good, 'prompt':'changed'})
    allowed, rejected = guard.filter_calls([current], arguments={'same':good}, proposal=proposal)
    assert not allowed and rejected
    assert parses[raw] == parses[current['arguments']] == 1
    assert _arguments(current, None)['prompt'] == 'changed'
    assert parses[current['arguments']] == 2


@pytest.mark.parametrize('raw', ['{"skill_id":[]}', '{"skill_id":{}}', '{"skill_id":'+ '['*1500 + '0' + ']'*1500 + '}'])
async def test_invalid_skill_and_recursive_image_do_not_start(raw):
    skills = state()
    await skills.initialize()
    current = dict(name='activate_skill', id='a', arguments=raw)
    proposal = av.ProposalArguments([current])
    skills.ordered_control_calls([current], proposal=proposal)
    result = await skills.activate(raw, proposal=proposal, call=current)
    assert result['code'] == 'SKILL_ACTIVATION_INVALID'
    skills.source.load.assert_not_awaited()
    if len(raw) > 1000:
        assert _arguments(dict(name='generate_image', arguments=raw), None) == {}


@pytest.mark.parametrize('raw', ['{"skill_id":"x","skill_id":"ecommerce-main-images"}',
                                '{"skill_id":[]}', '{"skill_id":{}}'])
async def test_unbound_invalid_key_never_prepares_workflow(monkeypatch, raw):
    from tests.test_skill_runtime_actor import actor, prepared
    from tests.test_skill_runtime import Source, item
    from services.handlers.chat import execution_engine
    from services.handlers.chat.execution_sink import CollectingExecutionSink

    runtime, p = actor(), prepared()
    source = Source([item('ecommerce-main-images')])
    runtime.skill_runtime = state(source)
    runtime.skill_coordination = True
    await runtime.skill_runtime.initialize()
    planner = AsyncMock()
    monkeypatch.setattr(execution_engine, '_planner_candidate', planner)
    await execution_engine._execute_skill_batch(
        prepared=p, calls=[dict(id='test', name='activate_skill', arguments=raw)],
        runtime=runtime, blocks=[], sink=CollectingExecutionSink(), start_times={}, turn=0,
        next_model_round=1, repeated_tool_call_guard=None, handler=object(),
    )
    planner.assert_not_awaited()
    source.load.assert_not_awaited()
    assert 'SKILL_ACTIVATION_INVALID' in str(p.messages)
