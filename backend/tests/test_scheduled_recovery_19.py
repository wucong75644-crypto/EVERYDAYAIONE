"""Scheduled replay preserves pin identity across unordered tool serialization."""
from copy import deepcopy
from uuid import uuid4

import pytest

from services.skills.runtime import SkillReplayError
from tests.test_scheduled_skill_snapshots import snapshot
from tests.test_skill_runtime import Source, item, state, activate


async def original():
    tools = ('file_search', 'web_search', 'file_delete')
    source = Source([item(key, tools=tools) for key in ('beta', 'alpha')])
    pins = snapshot(source)
    for pin in pins['skills']:
        pin['allowed_tool_names'] = list(tools)
    runtime = state(source, execution_mode='scheduled', authorized_tool_names=tools[:2])
    await runtime.initialize_scheduled(pins)
    return source, pins, runtime.checkpoint()


@pytest.mark.parametrize('mode', ['scheduled', 'preflight'])
async def test_old_tool_permutation_survives_restart_without_widening(mode):
    source, pins, saved = await original()
    for pin in saved['scheduled_snapshot']['skills']:
        pin['allowed_tool_names'].reverse()
    before = deepcopy(saved)
    recovered = state(source, execution_mode=mode, authorized_tool_names=['file_search', 'file_delete'])
    await recovered.initialize_scheduled(pins, saved)
    assert saved == before
    assert list(recovered.active) == ['beta', 'alpha']
    assert recovered.effective_allowed_tool_names == {'file_search'}
    assert not (await recovered.activate(activate('beta')))['ok']
    source.discover.assert_not_awaited()
    source.session_bindings.assert_not_awaited()


@pytest.mark.parametrize('change', ['order', 'revision', 'package_id', 'revision_id', 'body_sha256',
                                    'content_sha256', 'tools', 'duplicate', 'version', 'directory'])
async def test_only_tool_order_is_ignored(change):
    source, pins, saved = await original()
    snap = saved['scheduled_snapshot']
    first = snap['skills'][0]
    if change == 'order':
        snap['skills'].reverse()
    elif change == 'version':
        snap['version'] = 2
    elif change == 'directory':
        saved['directory'].reverse()
    elif change == 'revision':
        first['candidate']['revision'] = 'v2'
    elif change == 'package_id':
        first['candidate']['package_id'] = str(uuid4())
    elif change == 'revision_id':
        first[change] = str(uuid4())
    elif change == 'tools':
        first['allowed_tool_names'].pop()
    elif change == 'duplicate':
        first['allowed_tool_names'].append('file_delete')
    else:
        first[change] = '2' * 64
    source.load.reset_mock()
    with pytest.raises(SkillReplayError, match='SKILL_SCHEDULED_CHECKPOINT_MISMATCH'):
        await state(source, execution_mode='scheduled').initialize_scheduled(pins, saved)
    source.load.assert_not_awaited()


async def test_revoked_pin_stops_recovery_before_publication():
    from services.skills.contracts import SkillError

    source, pins, saved = await original()
    source.load.side_effect = SkillError('SKILL_PERMISSION_REVOKED')
    restored = state(source, execution_mode='scheduled')
    with pytest.raises(SkillReplayError, match='SKILL_PERMISSION_REVOKED'):
        await restored.initialize_scheduled(pins, saved)
    assert not restored.active
    source.discover.assert_not_awaited()
    source.session_bindings.assert_not_awaited()


async def test_old_empty_schedule_cannot_inherit_session_or_catalog():
    from services.skills.scheduled import EMPTY_SNAPSHOT

    source = Source()
    source.session_bindings.return_value = source.candidates
    first = state(source, execution_mode='scheduled')
    await first.initialize_scheduled(EMPTY_SNAPSHOT)
    recovered = state(source, execution_mode='scheduled')
    await recovered.initialize_scheduled(EMPTY_SNAPSHOT, first.checkpoint())
    assert not recovered.directory and not recovered.active
    assert not (await recovered.activate(activate()))['ok']
    source.discover.assert_not_awaited()
    source.session_bindings.assert_not_awaited()
    source.load.assert_not_awaited()


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('change', ['reverse', 'missing'])
async def test_replay_requires_complete_activation_in_dependency_order(version, change):
    source = Source([item('dependent', coordination={'kind': 'guidance', 'requires': ['helper']}),
                     item('helper', coordination={'kind': 'guidance'})])
    pins = snapshot(source)
    initial = state(source, execution_mode='scheduled')
    await initial.initialize_scheduled(pins)
    assert list(initial.active) == ['helper', 'dependent']
    saved = initial.checkpoint()
    if version == 1:
        saved['version'] = 1
        saved.pop('composition')
    restored = state(source, execution_mode='scheduled')
    await restored.initialize_scheduled(pins, saved)
    assert list(restored.active) == ['helper', 'dependent']
    if change == 'reverse':
        saved['active'].reverse()
    else:
        saved['active'].pop()
    source.load.reset_mock()
    broken = state(source, execution_mode='scheduled')
    with pytest.raises(SkillReplayError, match='SKILL_SCHEDULED_CHECKPOINT_MISMATCH'):
        await broken.initialize_scheduled(pins, saved)
    source.load.assert_not_awaited()
    assert not broken.active
