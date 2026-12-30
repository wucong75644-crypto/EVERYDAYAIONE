"""Task evidence counts must agree with the completion gate and restored state."""
import json

import pytest
from pydantic import ValidationError

from services.task_execution.contracts import Artifact, PlanStep, TaskError, TaskState
from services.task_execution.controller import TaskController
from services.task_execution.progress import project
from services.task_execution.reducer import complete_step, digest, finish, missing_requirements, register_artifacts
from tests.test_task_execution_reducer import artifact, plan, state


def test_current_verified_artifact_can_satisfy_two_goals_but_not_an_unread_source():
    initial = state()
    base = initial.requirements[0]
    other = base.model_copy(update={'id': 'second'})
    reading = base.model_copy(update={'id': 'read', 'validator': 'original.read'})
    initial = TaskState.model_validate({**initial.model_dump(), 'requirements': [base, other, reading]})
    current = plan(initial, (
        PlanStep(id='generate', title='Generate', requirement_ids=('report', 'second')),
        PlanStep(id='read', title='Read', depends_on=('generate',), requirement_ids=('read',)),
    ))
    file = artifact(current, 'generate', 'file', reference='private-location')
    current = register_artifacts(current, [file, artifact(current, 'read', 'file')])
    assert all(r['status'] == 'missing' for r in project(current)['requirement_coverage'])
    current = complete_step(current, 'generate', ['generate'])
    rows = project(current)['requirement_coverage']
    assert [r['status'] for r in rows] == ['complete', 'complete', 'missing']
    assert missing_requirements(current) == ('read',)
    assert 'private-location' not in json.dumps(rows)
    with pytest.raises(TaskError, match='TASK_STEP_DELIVERY_INCOMPLETE'):
        complete_step(current, 'read', ['read'])
    controller = TaskController(current, owner_task_id=current.root_task_id, commit=None)
    assert json.loads(controller.context_message()['content'].splitlines()[-1])['requirement_coverage'] == rows


def test_distinct_receipts_for_same_verified_workspace_file_count_once():
    initial = state()
    goal = initial.requirements[0].model_copy(update={'minimum': 2})
    initial = TaskState.model_validate({**initial.model_dump(), 'requirements': [goal]})
    current = plan(initial, tuple(PlanStep(id=k, title=k, contributes_to=('report',)) for k in ('a', 'b', 'c')))
    for key, source in [('a', 'one'), ('b', 'one'), ('c', 'two')]:
        proof = artifact(current, key, 'file', reference='receipt:' + key)
        proof = Artifact.model_validate({**proof.model_dump(), 'workspace_file_key': digest(source)})
        current = complete_step(register_artifacts(current, [proof]), key, [key])
        if key != 'c':
            assert project(current)['requirement_coverage'] == [
                {'id':'report', 'kind':'file', 'matched':1, 'minimum':2, 'status':'partial'}]
            assert missing_requirements(current) == ('report',)
            with pytest.raises(TaskError, match='TASK_DELIVERY_INCOMPLETE'):
                finish(current)
    assert project(finish(current))['completed_requirements'] == 1
    forged = current.model_dump()
    forged['status'] = 'completed'
    forged['artifacts'][2]['workspace_file_key'] = digest('one')
    with pytest.raises(ValidationError, match='TASK_DELIVERY_INCOMPLETE'):
        TaskState.model_validate(forged)


def test_historical_artifact_serialization_and_opaque_references_survive():
    old = artifact(state(), 'old', 'file').model_dump(mode='json')
    assert 'workspace_file_key' not in old
    assert Artifact.model_validate(old).model_dump(mode='json') == old
