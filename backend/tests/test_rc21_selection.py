"""Grant projection and history are independent of the purchasing transaction."""
import json
from types import SimpleNamespace as Obj

import pytest

from services.model_tool_offer import ConsumedTools
from services.task_execution import selection_offer as so
from services.task_execution.reducer import digest


@pytest.mark.parametrize('items', [[], [1, 2, 3], [1, 1], [4], [True], [1.0], None, '1', [{}]])
def test_invalid_delegated_choice_never_becomes_native(monkeypatch, items):
    raw = dict(scope=dict(items=[], max_images=2))
    r = Obj(image_selection=raw, checkpoint_base={})
    schema = so.contract(raw['scope'], [1, 2, 3])
    p = Obj(selection_offer=(digest(raw), schema, {}, {1: {}, 2: {}, 3: {}}),
            model_offer=ConsumedTools(functions={so.IMAGE: dict(parameters=schema)}))
    monkeypatch.setattr(so, 'current', lambda *_: True)
    calls = [dict(name=so.IMAGE, id='a', arguments=json.dumps(dict(action=so.ACTION, items=items)))]
    assert so.expand(r, None, p, calls, None) == calls
    assert not p.model_offer.functions and not r.checkpoint_base


def test_handoff_has_one_proposal_after_another_turn():
    parent = dict(name=so.IMAGE, id='model1', arguments=json.dumps(dict(action=so.ACTION)))
    window = dict(checkpoint={so.HISTORY: {'k': dict(parent=parent, children={'a': 2, 'b': 4})}})
    r = Obj(checkpoint_base={'_task_followup_window_history': [window]})
    messages = []
    for suffix, status in [('', 'pending_handoff'), (':continued', 'accepted')]:
        ids = ['a' + suffix, 'b' + suffix]
        messages.append(dict(role='assistant', tool_calls=[dict(id=i) for i in ids]))
        messages.extend(dict(role='tool', tool_call_id=i, content=status) for i in ids)
    assistant, receipt = so.aggregate(r, messages)
    assert assistant['tool_calls'][0]['id'] == receipt['tool_call_id'] == 'model1'
    assert json.loads(receipt['content']) == [dict(item_index=i, receipt='accepted') for i in (2, 4)]
    assert len(messages) == 6


def test_compact_selection_cannot_use_legacy_single_image_finish():
    grant = {'scope': {'items': [3]}, 'input_message_id': 'current'}
    entry = dict(selection=digest(grant), parent=dict(arguments=json.dumps(dict(action=so.ACTION))))
    r = Obj(image_selection=grant, checkpoint_base={'_task_followup_input_checkpoint': {so.HISTORY: {'k': entry}}})
    assert so.owns_receipt(r)
    r.image_selection = {**grant, 'input_message_id': 'other'}
    assert not so.owns_receipt(r)


@pytest.mark.parametrize('failure,action', [
    ('IMAGE_SELECTION_STALE', 'stop'),
    ('IMAGE_SELECTION_OFFER_CHANGED', 'stop'),
    ('IMAGE_SELECTION_ARGUMENTS_INVALID', 'repair_arguments'),
    ('IMAGE_SELECTION_ITEMS_INVALID', 'repair_arguments'),
    ('IMAGE_SELECTION_BATCH_INVALID', 'repair_arguments'),
])
async def test_selection_rejection_reaches_tool_history_without_dispatch(monkeypatch, failure, action):
    from services.handlers.chat import tool_argument_repairs
    from services.handlers.chat.execution_engine import _execute_tools
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from tests.test_model_directed_loop import case

    runtime, prepared, handler, request = case()
    raw = dict(scope=dict(items=[], max_images=2))
    runtime.image_selection = raw
    schema = so.contract(raw['scope'], [1, 2])
    prepared.selection_offer = (digest(raw), schema, {}, {1: {}, 2: {}})
    monkeypatch.setattr(so, 'current', lambda *_: failure != 'IMAGE_SELECTION_STALE')
    visible = {} if failure == 'IMAGE_SELECTION_OFFER_CHANGED' else schema
    proposal = dict(action=so.ACTION, items=[1])
    if failure == 'IMAGE_SELECTION_ARGUMENTS_INVALID':
        proposal.pop('action')
    if failure == 'IMAGE_SELECTION_ITEMS_INVALID':
        proposal['items'] = [2, 2]
    for attempt in range(tool_argument_repairs.LIMIT if action == 'repair_arguments' else 1):
        prepared.model_offer = ConsumedTools(functions={so.IMAGE: dict(parameters=visible)})
        calls = [dict(name=so.IMAGE, id=f'choice-{attempt}-{i}', arguments=json.dumps(proposal))
                 for i in range(2 if failure == 'IMAGE_SELECTION_BATCH_INVALID' else 1)]
        assert so.expand(runtime, request, prepared, calls, None) == calls
        assert prepared.model_offer.unavailable == failure
        await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request, calls=calls,
            blocks=[], turn=attempt, turn_text='', next_model_round=attempt + 1, previewed_call_ids=set(),
            cancellation_event=runtime.cancellation_event, sink=CollectingExecutionSink(), model_offer=prepared.model_offer)
        exhausted = attempt + 1 == tool_argument_repairs.LIMIT
        receipts = prepared.messages[-len(calls):]
        assert [row['tool_call_id'] for row in receipts] == [call['id'] for call in calls]
        for row in receipts:
            detail = json.loads(row['content'])
            assert detail['code'] == (tool_argument_repairs.EXHAUSTED if exhausted else failure)
            assert detail['submission_state'] == 'not_dispatched'
            assert detail['recovery']['action'] == ('stop' if exhausted else action)
        assert so.HISTORY not in runtime.checkpoint_base
        assert tool_argument_repairs.stopped(runtime, request) == exhausted
        handler._execute_tool_calls.assert_not_awaited()
