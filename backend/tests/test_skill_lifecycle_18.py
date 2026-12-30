"""Skill transitions must preserve host changes and leave dependencies intact."""
import json

import pytest

from services.skills.contracts import SkillError
from tests.test_skill_runtime import Source, activate, item, state
from tests.test_skill_scope_runtime import HOST, REQUIRED, method


def exit_args(key):
    return json.dumps({'skill_id': key})


async def test_exit_after_required_capability_revoked_never_restores_it():
    runtime = state(Source([method('inherit', required=REQUIRED)]), authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        runtime.restrict_tools({'file_search'})
    assert runtime.effective_allowed_tool_names == {'file_search'}
    assert (await runtime.deactivate(exit_args('report')))['ok']
    assert runtime.effective_allowed_tool_names == {'file_search'}


async def test_stale_staged_activation_cannot_undo_a_host_restriction():
    runtime = state(Source([method('inherit')]), authorized_tool_names=HOST)
    await runtime.initialize()
    pending = runtime.staged()
    assert (await pending.activate(activate()))['ok']
    runtime.restrict_tools({'file_search'})
    runtime.adopt(pending)
    assert runtime.effective_allowed_tool_names == {'file_search'}
    assert runtime.composition.effective_allowed_tool_names == ('file_search',)
    assert (await runtime.deactivate(exit_args('report')))['ok']
    assert runtime.effective_allowed_tool_names == {'file_search'}


async def test_exit_projection_and_dependency_recheck_on_switch():
    helper = item('helper', tools=HOST, coordination={'kind': 'guidance'})
    dependent = item('dependent', tools=['file_search'], coordination={'kind': 'guidance', 'requires': ['helper']})
    source = Source([helper, dependent])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate('helper')))['ok']
    assert (await runtime.activate(activate('dependent')))['ok']
    before = runtime.checkpoint()
    blocked = runtime.deactivation_blocker('helper')
    assert blocked == 'SKILL_DEPENDENCY_UNAVAILABLE'
    result = await runtime.deactivate(exit_args('helper'))
    assert result['code'] == blocked and result['state_unchanged']
    assert runtime.checkpoint() == before
    assert runtime.deactivation_blocker('dependent') is None
    assert (await runtime.deactivate(exit_args('dependent')))['ok']
    assert runtime.deactivation_blocker('helper') is None
    assert (await runtime.deactivate(exit_args('helper')))['ok']
    assert runtime.deactivation_blocker('helper') == 'SKILL_NOT_ACTIVE'
    assert source.load.await_count == 2


async def test_failed_staged_adoption_and_repeated_activation_do_not_revive_mandatory_tool():
    source = Source([method('inherit', required=REQUIRED)])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    pending = runtime.staged()
    assert (await pending.activate(activate()))['ok']
    runtime.restrict_tools({'file_search'})
    before = runtime.checkpoint()
    with pytest.raises(SkillError, match='SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'):
        runtime.adopt(pending)
    assert runtime.checkpoint() == before
    assert (await pending.activate(activate()))['code'] == 'SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'
    source.load.assert_awaited_once()


@pytest.mark.parametrize('binding', ['manual', 'session', 'scheduled'])
async def test_projected_binding_lock_matches_exit_result(binding):
    runtime = state()
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    if binding == 'manual':
        runtime.manual_skill_id = 'report'
    elif binding == 'session':
        runtime.session_skill_ids = ('report',)
    else:
        runtime.scheduled_snapshot = {}
    before = runtime.checkpoint()
    blocked = runtime.deactivation_blocker('report')
    assert blocked == 'SKILL_BINDING_LOCKED'
    assert (await runtime.deactivate(exit_args('report')))['code'] == blocked
    assert runtime.checkpoint() == before


async def test_activation_conflict_preserves_old_method_and_explicit_switch_is_possible():
    source = Source([method('inherit', required=REQUIRED), method('subset', key='reader', names=['file_search'])])
    runtime = state(source, authorized_tool_names=HOST)
    await runtime.initialize()
    assert (await runtime.activate(activate()))['ok']
    before = runtime.checkpoint()
    assert (await runtime.activate(activate('reader')))['code'] == 'SKILL_REQUIRED_CAPABILITY_UNAVAILABLE'
    assert runtime.checkpoint() == before
    source.load.assert_awaited_once()
    assert (await runtime.deactivate(exit_args('report')))['ok']
    assert (await runtime.activate(activate('reader')))['ok']
    assert runtime.effective_allowed_tool_names == {'file_search'}
    assert (await runtime.activate(activate('reader')))['code'] == 'SKILL_ALREADY_ACTIVE'
    assert list(runtime.active) == ['reader'] and source.load.await_count == 2
