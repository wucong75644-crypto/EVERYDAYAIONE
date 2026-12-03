"""Receipt identity from the actual 2026-12-03 incident, plus isolation checks."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from services.task_execution import request_resolution as rr
from services.task_execution.completion import execution_required
from services.task_execution.contracts import Artifact, CallBinding, ContinuationInput, Operation


def incident():
    data = json.loads((Path(__file__).parent / 'fixtures/image_completion_20261203.json').read_text())
    checkpoint = {rr.KEY: data['resolution']}
    state = NS(root_task_id=data['root_task_id'], results=[],
        operations=[Operation.model_validate(op) for op in data['operations']],
        artifacts=[Artifact.model_validate(a) for a in data['artifacts']],
        call_bindings=[CallBinding.model_validate(b) for b in data['call_bindings']])
    runtime = NS(task_id=data['task_id'], checkpoint_base=checkpoint,
        task_execution_state=state, task_direct_seen=data['direct_seen'],
        task_image_completion=ContinuationInput.model_validate(data['continuation']))
    request = NS(task_id=data['task_id'], params={}, context_anchor=NS(
        input_message_id=data['resolution']['input_message_id'], base_revision=data['base_context_revision']))
    return runtime, request


def test_actual_completed_receipt_satisfies_continuation_without_changing_submission_owner():
    r, q = incident()
    before = copy.deepcopy(r.task_execution_state.operations)
    assert str(before[0].owner_task_id) != r.task_id
    effects, reused = rr.current_image_effects(r, q)
    assert effects == before and not reused
    assert execution_required(r, q) is None
    assert rr.image_status_reply(r, q) == '本次图片任务已完成。'
    assert r.task_execution_state.operations == before


@pytest.mark.parametrize('fault', ['no_event', 'other_root', 'other_delivery', 'other_artifact',
    'other_source', 'other_call', 'other_step', 'other_fingerprint', 'other_input', 'not_completed'])
def test_completed_history_cannot_satisfy_an_unrelated_or_unverified_window(fault):
    r, q = incident()
    state = r.task_execution_state
    if fault == 'no_event':
        r.task_image_completion = None
    elif fault == 'other_root':
        r.task_image_completion = r.task_image_completion.model_copy(update={'logical_task_id': uuid4()})
    elif fault == 'other_delivery':
        state.artifacts[0] = state.artifacts[0].model_copy(update={'delivery_task_id': uuid4()})
    elif fault == 'other_artifact':
        r.task_image_completion = r.task_image_completion.model_copy(update={'event_artifact_ids': ()})
    elif fault == 'other_source':
        state.artifacts[0] = state.artifacts[0].model_copy(update={'source_task_id': uuid4()})
    elif fault == 'other_call':
        state.artifacts[0] = state.artifacts[0].model_copy(update={'source_call_id': 'unrelated-call'})
    elif fault == 'other_step':
        state.artifacts[0] = state.artifacts[0].model_copy(update={'step_id': 'unrelated-step'})
    elif fault == 'other_fingerprint':
        r.task_direct_seen = []
    elif fault == 'other_input':
        q.context_anchor.input_message_id = str(uuid4())
    elif fault == 'not_completed':
        state.operations[0] = state.operations[0].model_copy(update={'status': 'accepted'})
    assert rr.current_image_effects(r, q) == ([], False)
    if fault != 'other_input':
        assert execution_required(r, q)['remaining_items'] == 1


def test_duplicate_event_counts_one_original_effect():
    r, q = incident()
    incoming = r.task_image_completion
    r.task_image_completion = incoming.model_copy(update={'event_artifact_ids': incoming.event_artifact_ids * 2})
    assert len(rr.current_image_effects(r, q)[0]) == 1
    assert execution_required(r, q) is None


@pytest.mark.parametrize('matching_event', [False, True])
def test_only_current_verified_failure_is_reported_without_asking_for_resubmission(matching_event):
    r, q = incident()
    r.task_image_completion = r.task_image_completion.model_copy(update={'event_artifact_ids': ()})
    r.task_execution_state.artifacts = []
    operation = r.task_execution_state.operations[0]
    r.task_execution_state.operations[0] = operation.model_copy(update={'status': 'failed_after_dispatch'})
    r.checkpoint_base['_image_continuation_recovery'] = {
        'event_id': str(r.task_image_completion.event_id) if matching_event else str(uuid4()),
        'failures': [{'task_id': operation.receipt_ref.removeprefix('task:')}],
    }
    if matching_event:
        assert execution_required(r, q) is None
        assert rr.image_status_reply(r, q) == '本次图片请求未全部成功，请查看具体错误。'
    else:
        assert rr.current_image_effects(r, q) == ([], False)
