"""Explicit scope must survive activation, replay and scheduled projection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.skills import scheduled
from services.skills.contracts import SkillError
from services.skills.runtime import SkillReplayError
from tests.test_scheduled_skill_snapshots import snapshot
from tests.test_skill_resolver import candidate, context
from tests.test_skill_runtime import Source, activate, state


HOST = {'file_search', 'web_search'}
REQUIRED = ['platform.web_search']


def method(mode, *, key='report', names=None, required=()):
    scope = {'mode': mode}
    if names is not None:
        scope['names'] = names
    return candidate(skill_key=key, catalog_metadata={
        'tool_scope': scope, 'model_selectable': True,
        'required_capabilities': required, 'execution_modes': ['interactive', 'scheduled'],
    })


@pytest.mark.parametrize('metadata,expected', [
    ({}, set()),
    ({'allowed_tool_names': []}, set()),
    ({'tool_policy': 'platform'}, HOST),
    ({'tool_policy': 'platform', 'required_capabilities': REQUIRED}, {'web_search'}),
    ({'tool_scope': {'mode': 'inherit'}}, HOST),
    ({'tool_scope': {'mode': 'inherit'}, 'required_capabilities': REQUIRED}, HOST),
    ({'tool_scope': {'mode': 'subset', 'names': ['file_search', 'file_delete']}}, {'file_search'}),
    ({'tool_scope': {'mode': 'none'}}, set()),
])
async def test_declaration_roundtrip_keeps_revision_and_host_ceiling(metadata, expected):
    source = Source([candidate(catalog_metadata={'model_selectable': True, **metadata})])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    source.load.assert_not_awaited()
    assert (await runtime.activate(activate()))['ok']
    assert runtime.effective_allowed_tool_names == expected
    saved = runtime.checkpoint()
    restored = state(source)  # A later host can also access file_delete.
    await restored.initialize(saved)
    assert restored.effective_allowed_tool_names == expected
    assert restored.checkpoint() == saved
    source.discover.assert_awaited_once()


async def test_inherited_requirement_is_checked_again_for_siblings_and_restore():
    source = Source([method('inherit', required=REQUIRED), method('none', key='other')])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    saved = runtime.checkpoint()
    assert (await runtime.activate(activate('other')))['code'] == 'SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'
    assert runtime.checkpoint() == saved
    source.load.assert_awaited_once()
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        runtime.restrict_tools({'file_search'})
    restored = state(source, authorized_tool_names={'file_search'})
    with pytest.raises(SkillReplayError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        await restored.initialize(saved)
    assert not restored.active
    source.load.assert_awaited_once()


async def test_subset_cannot_override_required_or_recover_revoked_access():
    source = Source([method('inherit'), method('subset', key='reader', names=['file_search']),
                     method('subset', key='conflict', names=['file_search'], required=REQUIRED)])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate('conflict')))['code'] == 'SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'
    assert not runtime.active
    source.load.assert_not_awaited()
    assert (await runtime.activate(activate()))['ok']
    assert (await runtime.activate(activate('reader')))['ok']
    runtime.restrict_tools({'file_search'})
    assert (await runtime.deactivate('{"skill_id":"reader"}'))['ok']
    assert runtime.effective_allowed_tool_names == {'file_search'}


async def test_tampered_active_and_unknown_scope_are_never_restored_as_inherit():
    source = Source([method('none')])
    runtime = state(source)
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    saved = runtime.checkpoint()
    saved['active'][0]['effective_allowed_tool_names'] = ['file_search']
    with pytest.raises(SkillReplayError, match='SKILL_REPLAY_TOOL_SCOPE_INVALID'):
        await state(source).initialize(saved)
    saved = runtime.checkpoint()
    saved['directory'][0]['catalog_metadata']['tool_scope']['mode'] = 'unrecognized'
    with pytest.raises(SkillReplayError, match='SKILL_REPLAY_CHECKPOINT_INVALID'):
        await state(source).initialize(saved)


@pytest.mark.parametrize('entry,expected', [
    (method('inherit'), HOST),
    (method('subset', names=['web_search']), {'web_search'}),
    (method('none'), set()),
])
def test_scheduled_read_never_expands_revision_scope(entry, expected):
    pins = snapshot(Source([entry]))
    pins['skills'][0]['allowed_tool_names'] = sorted(HOST)
    assert scheduled.snapshot_ceiling(pins, HOST) == expected


def scheduled_source(monkeypatch, candidates, permitted):
    source = Source(candidates)
    source.repository = SimpleNamespace(
        assigned_revision=lambda *_: SimpleNamespace(id=uuid4(), reviewed=True),
        scheduled_candidates=lambda key, _: [c for c in source.candidates if c.skill_key == key])
    source._resolution_context = AsyncMock(return_value=context(execution_mode='scheduled'))
    from core.config import get_settings
    settings = get_settings().model_copy(update={'skill_runtime_enabled': True, 'skill_catalog_enabled': True})
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr(scheduled, '_executor', AsyncMock(return_value=(
        SimpleNamespace(tool_runtime=SimpleNamespace(context=lambda: None)), permitted)))
    monkeypatch.setattr(scheduled, 'ActorSkillSource', lambda *_: source)
    return source, dict(db=None, owner='test', org='o', task_id='t')


async def test_scheduled_options_and_binding_share_required_capability_check(monkeypatch):
    missing = method('inherit', key='requires_web', required=REQUIRED)
    usable = method('subset', names=['file_search', 'web_search'])
    source, env = scheduled_source(monkeypatch, [missing, usable], {'file_search'})
    options = await scheduled.scheduled_skill_options(**env)
    assert [o['skill_id'] for o in options] == ['report']
    source.load.assert_not_awaited()
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        await scheduled.bind_scheduled_skills(**env, selections=[{'skill_id': missing.skill_key, 'revision': 'v1'}])
    source.load.assert_not_awaited()
    pins = await scheduled.bind_scheduled_skills(**env, selections=[{'skill_id': usable.skill_key, 'revision': 'v1'}])
    assert pins['skills'][0]['allowed_tool_names'] == ['file_search']


@pytest.mark.parametrize('reverse', [False, True])
async def test_scheduled_multiple_methods_check_final_intersection_before_load(monkeypatch, reverse):
    candidates = [method('inherit', required=REQUIRED), method('subset', key='reader', names=['file_search'])]
    if reverse:
        candidates.reverse()
    source, env = scheduled_source(monkeypatch, candidates, HOST)
    selections = [{'skill_id': c.skill_key, 'revision': c.revision} for c in candidates]
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        await scheduled.bind_scheduled_skills(**env, selections=selections)
    pins = snapshot(source)
    for pin in pins['skills']:
        pin['allowed_tool_names'] = sorted(HOST)
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        scheduled.snapshot_ceiling(pins, HOST)
    source.load.assert_not_awaited()


async def test_none_keeps_method_instructions_and_exit_available():
    runtime = state(Source([method('none')]), authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    assert not runtime.effective_allowed_tool_names
    assert 'Read orders.' in str(runtime.messages())
    assert (await runtime.deactivate('{"skill_id":"report"}'))['ok']
    assert runtime.effective_allowed_tool_names == HOST


async def test_scheduled_recheck_rejects_revocation_before_loading_body(monkeypatch):
    source, env = scheduled_source(monkeypatch, [method('inherit', required=REQUIRED)], {'file_search'})
    pins = snapshot(source)
    pins['skills'][0]['allowed_tool_names'] = sorted(HOST)
    monkeypatch.setattr(scheduled, 'source_for_executor', lambda *_: source)
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        await scheduled.validate_scheduled_skills(**env, snapshot=pins)
    source.load.assert_not_awaited()


async def test_restore_narrows_removed_optional_tools_without_rejecting_method():
    source = Source([method('inherit', required=REQUIRED)])
    original = state(source, platform_tool_names=HOST)
    await original.initialize()
    assert (await original.activate(activate()))['ok']
    restored = state(source, platform_tool_names={'web_search'})
    await restored.initialize(original.checkpoint())
    assert restored.effective_allowed_tool_names == {'web_search'}
