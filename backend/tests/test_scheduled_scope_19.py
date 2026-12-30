"""Scheduled selection, pinned preflight and live policy share the same revision scope."""
from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from services.skills.contracts import SkillError
from services.skills.scheduled import (
    ScheduledSkillSnapshot, bind_scheduled_skills, scheduled_skill_options,
    snapshot_ceiling, validate_scheduled_skills,
)
from tests.test_scheduled_skill_snapshots import snapshot
from tests.test_skill_runtime import Source, item
from tests.test_skill_scope_runtime import HOST, REQUIRED, method, scheduled_source


def legacy(key, tools=(), **metadata):
    return item(key, tools=tools, execution_modes=['scheduled'], **metadata)


def selections(*entries):
    return [dict(skill_id=c.skill_key, revision=c.revision) for c in entries]


@pytest.mark.parametrize('reverse', [True, False])
async def test_legacy_required_intersection_is_checked_before_body_or_dispatch(monkeypatch, reverse):
    entries = [legacy('requires_web', required_capabilities=REQUIRED), legacy('file', ['file_search'])]
    if reverse:
        entries.reverse()
    source, env = scheduled_source(monkeypatch, entries, HOST)
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        await bind_scheduled_skills(**env, selections=selections(*entries))
    source.load.assert_not_awaited()
    pins = snapshot(source)
    for pin in pins['skills']:
        pin['allowed_tool_names'] = sorted(HOST)
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        snapshot_ceiling(pins, HOST)


async def test_optional_old_name_outside_capability_does_not_veto_valid_selection(monkeypatch):
    entry = legacy('web', ['web_search', 'file_delete'], required_capabilities=REQUIRED)
    source, env = scheduled_source(monkeypatch, [entry], HOST)
    options = await scheduled_skill_options(**env)
    assert [o['skill_id'] for o in options] == ['web']
    source.load.assert_not_awaited()
    pins = await bind_scheduled_skills(**env, selections=selections(entry))
    assert pins['skills'][0]['allowed_tool_names'] == ['web_search']
    assert snapshot_ceiling(pins, HOST) == {'web_search'}


@pytest.mark.parametrize('entry,error', [
    (legacy('danger', ['file_delete']), 'SKILL_SCHEDULED_TOOL_DENIED'),
    (legacy('missing', required_capabilities=REQUIRED), 'SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'),
    (legacy('unknown', allowed_capabilities=['platform.unknown']), 'SKILL_UNKNOWN_CAPABILITY'),
])
async def test_ineligible_method_is_not_offered_or_bound(monkeypatch, entry, error):
    source, env = scheduled_source(monkeypatch, [entry], {'file_search'})
    assert await scheduled_skill_options(**env) == []
    with pytest.raises(SkillError, match=error):
        await bind_scheduled_skills(**env, selections=selections(entry))
    source.load.assert_not_awaited()


@pytest.mark.parametrize('entry,expected', [
    (legacy('empty'), set()),
    (legacy('reader', ['file_search']), {'file_search'}),
    (legacy('platform', tool_policy='platform'), HOST),
    (legacy('limited', tool_policy='platform', required_capabilities=REQUIRED), {'web_search'}),
    (method('inherit', required=REQUIRED), HOST),
    (method('none'), set()),
])
def test_extra_pin_names_never_override_revision(entry, expected):
    pins = snapshot(Source([entry]))
    pins['skills'][0]['allowed_tool_names'] = sorted(HOST)
    assert snapshot_ceiling(pins, HOST | {'added'}) == expected
    assert snapshot_ceiling(pins, HOST) == expected


async def test_live_policy_rejects_excess_name_even_with_an_enlarged_pin(monkeypatch):
    entry = legacy('reader', ['file_search'])
    source, env = scheduled_source(monkeypatch, [entry], HOST)
    pins = snapshot(source)
    pins['skills'][0]['allowed_tool_names'] = sorted(HOST)
    monkeypatch.setattr('services.skills.scheduled.source_for_executor', lambda *_: source)
    with pytest.raises(SkillError, match='SKILL_SCHEDULED_TOOL_DENIED'):
        await validate_scheduled_skills(**env, snapshot=pins, policy={'allowed_tools': sorted(HOST)})
    source.load.assert_not_awaited()


async def test_unreviewed_revision_never_listed_or_loaded(monkeypatch):
    entry = method('inherit')
    source, env = scheduled_source(monkeypatch, [entry], HOST)
    source.repository.assigned_revision = Mock(return_value=SimpleNamespace(reviewed=False))
    assert await scheduled_skill_options(**env) == []
    with pytest.raises(SkillError, match='SKILL_SCHEDULED_REVIEW_REQUIRED'):
        await bind_scheduled_skills(**env, selections=selections(entry))
    source.load.assert_not_awaited()


def test_old_unsorted_pin_serializes_canonically_without_reordering_methods():
    pins = snapshot(Source([method('inherit', key='z'), method('inherit', key='a')]))
    names = ['web_search', 'generate_image', 'file_search', 'code_execute', 'file_delete']
    pins['skills'][0]['allowed_tool_names'] = names
    dumped = ScheduledSkillSnapshot.parse(pins).model_dump(mode='json')
    assert dumped['skills'][0]['allowed_tool_names'] == sorted(names)
    assert [p['candidate']['skill_key'] for p in dumped['skills']] == ['z', 'a']
    assert pins['skills'][0]['allowed_tool_names'] == names
