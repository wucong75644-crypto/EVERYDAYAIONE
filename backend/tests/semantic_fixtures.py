"""Frozen upstream decisions for consumer tests; never classify test wording."""
from dataclasses import is_dataclass, replace
from services.agent.image.ecommerce_planner.workflow import ImageRequestContext


def semantic_request(request, intent, **context):
    frame = ImageRequestContext.model_validate(context)
    params = {**(getattr(request, 'params', None) or {}), '_ecom_workflow': {
        'intent': intent, 'request_context': frame.model_dump(mode='json', exclude_none=True)}}
    if is_dataclass(request):
        return replace(request, params=params)
    from copy import copy
    result = copy(request)
    result.params = params
    return result


def observed_revision(runtime, request, row, indices=None):
    """Consumer fixture: a scoped read of this immutable version already succeeded.

    End-to-end read-before-write behavior is tested through the actual READ
    tool separately; consumers here exercise revision/approval invariants.
    """
    from services.task_execution.content_objects import _load_record
    from services.task_execution.content_revision import record_read
    for index in indices or [i['item_index'] for i in row['items']]:
        artifact, record, _ = _load_record(runtime.task_execution_state,
            {'artifact_id': row['artifact_id'], 'item_index': index})
        record_read(runtime, request, artifact, record, index)


def content_followup_window(runtime, prepared, request, text):
    """Project a new authenticated-turn fixture through the real followup reducer.

    SQL ownership/adoption is covered by test_content_objects_postgres; this
    fixture only supplies its resulting window to storage consumer tests.
    """
    import copy
    from uuid import uuid4
    from services.task_execution.followup import payload, FollowupObservation
    from services.task_execution.contracts import TaskState
    message_id = str(uuid4())
    source = {'checkpoint': {**copy.deepcopy(runtime.checkpoint_base),
                            'messages': copy.deepcopy(prepared.messages)},
              'state': runtime.task_execution_state.model_dump(mode='json'),
              'input_message_id': message_id, 'message': text}
    projected = payload(source, {'messages': [{'role': 'user', 'content': text}]},
        task_id=runtime.task_id, turn_id=runtime.turn_id, model_round=1, usage={},
        observation=FollowupObservation(relation='amend', evidence=(text,)))
    runtime.checkpoint_base = projected
    runtime.task_execution_state = TaskState.model_validate(projected['_task_execution'])
    runtime.committed_task_execution_revision = runtime.task_execution_state.revision
    runtime.task_bootstrap = replace(runtime.task_bootstrap, input_message_id=message_id)
    prepared.messages = copy.deepcopy(projected['messages'])
    from types import SimpleNamespace
    anchor = getattr(request, 'context_anchor', None)
    values = dict(vars(anchor)) if anchor is not None else {}
    return replace(request, context_anchor=SimpleNamespace(**{**values, 'input_message_id': message_id}))
