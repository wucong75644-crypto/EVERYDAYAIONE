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
