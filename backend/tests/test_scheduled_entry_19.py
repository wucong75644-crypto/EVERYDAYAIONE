"""Scheduled changes keep the reviewed pins and the server's execution identity."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.changeset.contracts import ChangeSetContext, NormalizeRequest, PreflightRequest, AuthorizeRequest
from services.scheduler.scheduled_task_change_adapter import ScheduledTaskChangeAdapter, task_snapshot
from services.scheduler.task_submission import submission_assessment, plan_inputs_unchanged
from services.skills.scheduled import EMPTY_SNAPSHOT
from services.skills.contracts import SkillError
from tests.test_scheduled_skill_snapshots import snapshot
from tests.test_skill_runtime import Source, item
from tests.test_scheduled_task_changeset_adapter import _Db


def binding(revision='v1'):
    return snapshot(Source([item(revision=revision, execution_modes=['scheduled'])]))


def context(operation):
    base = dict(name='report', prompt='report', schedule_type='daily', cron_expr='0 9 * * *', max_credits=10, retry_count=1, timeout_sec=180,
                push_target={'type':'web', 'user_id':'editor'}, data_scope={'kind':'task_prompt'},
                skill_revision_snapshot=binding(), plan_snapshot={'version':1},
                execution_policy={'version':1, 'allowed_tools':['file_search']})
    return ChangeSetContext(id='change', org_id='org', resource_type='scheduled_task', resource_id='task',
        operation=operation, base_revision='2', base_snapshot={} if operation=='create' else base,
        proposed_snapshot=base, patch=(), diff={}, policy_snapshot={}, plan_snapshot=base['plan_snapshot'])


@pytest.fixture
def adapter():
    return ScheduledTaskChangeAdapter(_Db([{'user_id':'owner'}]), user_id='editor', org_id='org')


@pytest.mark.parametrize('change', ['time', 'unbind', 'version', 'same'])
async def test_update_review_matches_actual_pin_change(monkeypatch, adapter, change):
    ctx = context('update')
    base = ctx.base_snapshot
    before = base['skill_revision_snapshot']
    before['skills'][0]['allowed_tool_names'] = ['web_search','file_search']
    updated = deepcopy(before)
    updated['skills'][0]['allowed_tool_names'].reverse()
    bound = {'unbind':EMPTY_SNAPSHOT, 'version':binding('v2')}.get(change, updated)
    binder = AsyncMock(return_value=bound)
    monkeypatch.setattr('services.skills.scheduled.bind_scheduled_skills', binder)
    selected = [] if change=='unbind' else [{'skill_id':'report','revision':'v2' if change=='version' else 'v1'}]
    patch = {'time_str':'10:00'} if change=='time' else {'skills':selected}
    result = (await adapter.normalize(NormalizeRequest(context=ctx, proposed_snapshot=patch))).proposed_snapshot
    if change=='time':
        binder.assert_not_awaited()
    else:
        binder.assert_awaited_once_with(adapter.db, owner='owner', org='org', task_id='task', selections=selected)
    changed = change in {'unbind', 'version'}
    assert result['skill_revision_snapshot'] == (bound if changed else before)
    assert result['execution_policy'] == base['execution_policy']
    assert plan_inputs_unchanged(base, result) is not changed
    decision = submission_assessment('update', base, result, self_target=True)
    assert decision.requires_approval is changed, decision.reasons
    assert ('skill_binding_changed' in decision.reasons) is changed


@pytest.mark.parametrize('operation,expected', [('create','editor'), ('update','owner')])
async def test_preflight_keeps_execution_identity_and_policy(monkeypatch, adapter, operation, expected):
    ctx = context(operation)
    pinned = binding()
    binder = AsyncMock(return_value=pinned)
    monkeypatch.setattr('services.skills.scheduled.bind_scheduled_skills', binder)
    raw = dict(ctx.proposed_snapshot, id='other', org_id='other', user_id='other', execution_id='other',
               tool_policy_snapshot={'allowed_tools':['web_search']}, skills=[{'skill_id':'report','revision':'v1'}])
    raw.pop('skill_revision_snapshot')
    proposed = (await adapter.normalize(NormalizeRequest(context=ctx, proposed_snapshot=raw))).proposed_snapshot
    policy = raw['execution_policy']
    ctx = replace(ctx, proposed_snapshot=proposed, plan_snapshot={'tool_policy':policy})
    agent = Mock()
    agent.return_value.execute = AsyncMock(return_value=SimpleNamespace(
        status='success', completion_gate={'passed':True}, summary='ok', tools_called=[]))
    monkeypatch.setattr('services.agent.scheduled_task_agent.ScheduledTaskAgent', agent)
    assert (await adapter.preflight(PreflightRequest(context=ctx))).passed
    task = agent.call_args.args[1]
    assert binder.await_args.kwargs['owner'] == expected
    assert (task['user_id'], task['id'], task['org_id']) == (expected,'task','org')
    assert task['skill_revision_snapshot'] == pinned
    assert task.get('tool_policy_snapshot', task['execution_policy']) == task['execution_policy']
    assert task.get('execution_id', 'task') == 'task'


async def test_resume_checks_original_revision_under_owner(monkeypatch, adapter):
    ctx = context('resume')
    proposed = dict(task_snapshot(ctx.base_snapshot), next_run_at='2030-01-01T00:00:00Z')
    result = await adapter.normalize(NormalizeRequest(context=ctx, proposed_snapshot=proposed))
    ctx = replace(ctx, proposed_snapshot=result.proposed_snapshot)
    validate = AsyncMock(side_effect=SkillError('SKILL_SCHEDULED_TOOL_DENIED'))
    monkeypatch.setattr('services.skills.scheduled.validate_scheduled_skills', validate)
    monkeypatch.setattr('services.permissions.checker.check_permission', AsyncMock(return_value=True))
    decision = await adapter.authorize(AuthorizeRequest(context=ctx, actor_id='editor', actor_type='user'))
    assert not decision.allowed and 'SKILL_SCHEDULED_TOOL_DENIED' in decision.reasons
    validate.assert_awaited_once_with(adapter.db, owner='owner', org='org', task_id='task',
        snapshot=ctx.base_snapshot['skill_revision_snapshot'], policy=ctx.base_snapshot['execution_policy'])


@pytest.mark.parametrize('patch', [{'time_str':'10:00'}, {'skills':[]},
                                  {'skills':[{'skill_id':'report', 'revision':'v2'}]}])
async def test_chat_update_submits_only_explicit_changes(patch, monkeypatch):
    from services.scheduler.chat_task_manager import ChatTaskManager
    manager = ChatTaskManager(object(), 'editor', 'org', structured_input=True, submission_mode='apply_if_allowed')
    base = dict(context('update').base_snapshot, id='task')
    manager._find_task = AsyncMock(return_value=base)
    begin = AsyncMock(return_value={'status':'draft', 'operation':'update'})
    monkeypatch.setattr('services.scheduler.scheduled_task_change_adapter.ScheduledTaskChangeSetService.begin', begin)
    result = await manager.handle('update', {'task_id':'task','definition':patch})
    assert result['type'] == 'change_set', result
    assert begin.await_args.kwargs['proposed_snapshot'] == patch
    assert begin.await_args.kwargs['base_snapshot'] == base


def test_order_only_change_preserves_review_but_duplicate_does_not():
    base = context('update').base_snapshot
    base['skill_revision_snapshot']['skills'][0]['allowed_tool_names'] = ['file_search','web_search','code_execute']
    target = deepcopy(base)
    names = target['skill_revision_snapshot']['skills'][0]['allowed_tool_names']
    names.reverse()
    assert plan_inputs_unchanged(base, target)
    assert not submission_assessment('update', base, target, self_target=True).requires_approval
    names.append('file_search')
    assert not plan_inputs_unchanged(base, target)
    assert submission_assessment('update', base, target, self_target=True).requires_approval


async def test_draft_preflight_uses_bound_owner_and_generated_id(monkeypatch):
    from services.scheduler.scheduled_task_workflow import create_draft_and_preflight
    policy = Mock()
    policy.as_dict.return_value = {'version':1, 'allowed_tools':['file_search']}
    monkeypatch.setattr('services.scheduler.scheduled_task_workflow.create_plan', AsyncMock(return_value=({},policy)))
    agent = Mock()
    agent.return_value.execute = AsyncMock(return_value=SimpleNamespace(
        status='success', completion_gate={'passed':True}, summary='ok', tools_called=[]))
    monkeypatch.setattr('services.agent.scheduled_task_agent.ScheduledTaskAgent', agent)
    raw = dict(context('update').base_snapshot, user_id='other', org_id='other', id='other',
               tool_policy_snapshot={'allowed_tools':['web_search']}, execution_id='other')
    db = Mock()
    db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{'id':'draft'}]
    await create_draft_and_preflight(db=db, org_id='org', user_id='editor', execution_owner_id='owner',
                                     source_task_id='task', definition=raw)
    task = agent.call_args.args[1]
    assert (task['user_id'], task['org_id']) == ('owner','org')
    assert task['id'] != 'other' and 'execution_id' not in task
    assert 'tool_policy_snapshot' not in task and task['execution_policy'] == policy.as_dict()
    assert task['skill_revision_snapshot'] == raw['skill_revision_snapshot']
