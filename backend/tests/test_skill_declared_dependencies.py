"""Declared prerequisites of a hand-picked Skill use this turn's grants only."""
from dataclasses import replace

import pytest

from services.handlers.chat.execution_engine import execute_chat
from services.skills.contracts import SkillError
from services.skills.feedback import skill_step
from tests.test_chat_execution_engine import _request
from tests.test_skill_manual_selection import SELECTION, execution
from tests.test_skill_runtime import Source, item, state
from tests.test_skill_runtime_actor import actor, handler


def method(key, *requires, **kwargs):
    return item(key, coordination={'kind': 'guidance', 'requires': requires}, **kwargs)


async def test_manual_dependency_chain_is_atomic_transient_and_pinned_on_resume():
    source = Source([method('report', 'helper', model_selectable=False), method('helper', 'base'),
                     method('base', revision='v2'), method('unrelated')], body='instructions')
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    result = await runtime.activate_required()
    assert result['ok']
    assert list(runtime.active) == ['base', 'helper', 'report']
    assert not runtime.session_skill_ids
    assert runtime.effective_allowed_tool_names == {'file_search'}
    assert runtime.deactivation_blocker('helper') == 'SKILL_DEPENDENCY_UNAVAILABLE'
    saved = runtime.checkpoint()
    restored = state(source)
    await restored.initialize(saved)
    assert restored.active['base'].revision == 'v2'
    assert restored.checkpoint() == saved
    source.discover.assert_awaited_once()


@pytest.mark.parametrize('extra', [
    [],
    [method('helper', model_selectable=False)],
    [method('helper', 'report')],
    [method('helper', 'helper')],
])
async def test_hidden_missing_or_cyclic_dependency_does_not_open_any_body(extra):
    source = Source([method('report', 'helper'), *extra])
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    before = runtime.checkpoint()
    result = await runtime.activate_required()
    assert result['code'] == 'SKILL_DEPENDENCY_UNAVAILABLE'
    assert runtime.checkpoint() == before
    source.load.assert_not_awaited()
    assert 'helper' not in str(skill_step(result, runtime, step_id='required-skills'))


async def test_manual_dependency_prefers_existing_session_revision():
    pinned = method('helper', revision='v1', model_selectable=False)
    source = Source([method('report', 'helper'), method('helper', revision='v2')])
    source.session_bindings.return_value = [pinned]
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    assert (await runtime.activate_required())['ok']
    assert runtime.active['helper'].revision == 'v1'
    assert runtime.session_skill_ids == ('helper',)
    assert source.load.await_count == 2


async def test_dependency_revocation_discards_staged_methods_and_ceiling():
    source = Source([method('report', 'helper'), method('helper', 'base'), method('base')])
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    before = runtime.checkpoint()

    async def load(candidate):
        if candidate.skill_key == 'helper':
            raise SkillError('SKILL_ACCESS_DENIED')
        return await source._load(candidate)

    source.load.side_effect = load
    result = await runtime.activate_required()
    assert not result['ok'] and '依赖' in skill_step(result, runtime, step_id='required-skills')['reason']
    assert runtime.checkpoint() == before
    assert source.load.await_count == 2


async def test_manual_chat_reports_actual_dependencies_before_first_model(execution):
    source, model, _ = execution
    source.discover.return_value = [method('report', 'helper', name='报告'), method('helper', name='辅助')]
    runtime = actor()
    result = await execute_chat(handler=handler(), request=replace(_request(), selected_skill=SELECTION),
                                runtime=runtime)
    steps = [b for b in result.content_blocks if b['type'] == 'skill_step']
    assert [b['name'] for b in steps] == ['辅助', '报告']
    assert all(b['status'] == 'completed' for b in steps)
    assert 'helper' in str(model.await_args.args[0].messages)
    assert runtime.skill_runtime.session_skill_ids == ()


async def test_bounded_directory_reserves_explicit_dependencies(monkeypatch):
    monkeypatch.setattr('services.skills.runtime.MAX_DIRECTORY_ENTRIES', 2)
    runtime = state(Source([method('other'), method('report', 'helper'), method('helper')]))
    await runtime.initialize(selection=SELECTION)
    assert set(runtime.directory) == {'report', 'helper'}
    assert (await runtime.activate_required())['ok']


async def test_capacity_failure_before_partial_load():
    source = Source([method('report', 'a', 'b', 'c'), method('a', 'd'), method('b'), method('c'), method('d')])
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    assert (await runtime.activate_required())['code'] == 'SKILL_TURN_BUDGET_EXCEEDED'
    source.load.assert_not_awaited()


async def test_automatic_selection_exposes_only_eligible_dependencies():
    source = Source([method('report', 'helper', 'hidden'), method('helper'), method('hidden', model_selectable=False)])
    runtime = state(source)
    await runtime.initialize()
    description = runtime.activation_schema()['function']['description']
    assert 'report' in description and 'helper' in description and 'hidden' not in description
    source.load.assert_not_awaited()


async def test_preview_explains_catalog_eligibility_and_session_precedence(monkeypatch):
    from core.config import get_settings
    from services.skills.chat_creation import chat_access_preview
    source = Source([method('auto'), method('manual', model_selectable=False), method('fixed', revision='v2')])
    source.session_bindings.return_value = [method('fixed', revision='v1')]
    monkeypatch.setattr('services.skills.runtime_source.ActorSkillSource', lambda *_: source)
    for keys, expected in [
        (('auto', 'manual', 'unknown'), ['同时启用依赖 auto', 'manual 仅可手选', 'unknown 当前不可用']),
        (('fixed',), ['固定版本 v1']),
    ]:
        data = method('report', *keys).catalog_metadata.model_dump(mode='json')
        result = await chat_access_preview(object(), 'me', None, 'conversation', data, get_settings())
        assert all(any(text in w for w in result['warnings']) for text in expected)
        assert 'v2' not in str(result)
    source.load.assert_not_awaited()


async def test_manual_selection_never_recovers_removed_session_pin_from_live_catalog():
    fixed = method('fixed', 'helper')
    source = Source([method('report', 'helper'), method('helper', revision='v2')])
    source.session_bindings.return_value = [fixed]
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    assert (await runtime.activate_required())['code'] == 'SKILL_DEPENDENCY_UNAVAILABLE'
    source.load.assert_not_awaited()


async def test_conflict_feedback_distinguishes_retained_and_not_applied_methods():
    source = Source([method('report', name='报告'), method('other', name='摘要')])
    runtime = state(source)
    await runtime.initialize(selection=SELECTION)
    assert (await runtime.activate_required())['ok']
    result = {'code': 'SKILL_WORKFLOW_CONFLICT', 'conflicting_skills': ['report', 'other', 'hidden']}
    reason = skill_step(result, runtime, step_id='activate')['reason']
    assert '仍在使用 报告' in reason and '未启用 摘要' in reason and 'hidden' not in reason


async def test_resume_never_duplicates_dependency_steps_or_discovers_new_revision(execution):
    import copy
    from services.conversation_commands import SafePoint, ConversationCommand, CommandType
    from services.conversation_state import ConversationPauseRequested

    source, model, _ = execution
    source.discover.return_value = [method('report', 'helper'), method('helper', revision='v1')]
    runtime, checkpoints = actor(), []

    async def save(point, payload):
        checkpoints.append(copy.deepcopy(payload))
        if point is SafePoint.AFTER_SKILL_ACTIVATION:
            runtime.push(ConversationCommand('pause', CommandType.PAUSE, 'conv-1', 'task-1', 'turn-1'))
        return {'outcome': 'saved'}

    runtime._replay_checkpoint_callback = save
    request = replace(_request(), selected_skill=SELECTION)
    with pytest.raises(ConversationPauseRequested):
        await execute_chat(handler=handler(), request=request, runtime=runtime)
    model.assert_not_awaited()
    source.discover.return_value = [method('helper', revision='v2')]
    result = await execute_chat(handler=handler(), request=replace(request, replay_context=checkpoints[-1]),
                                runtime=actor())
    assert [(step['name'], step['revision']) for step in result.content_blocks if step['type'] == 'skill_step'] == [
        ('helper', 'v1'), ('report', 'v1')]
    source.discover.assert_awaited_once()
