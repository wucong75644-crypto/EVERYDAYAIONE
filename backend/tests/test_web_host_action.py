"""Web Actor admission survives full checkpoint replacement without guessing old grants."""
from unittest.mock import Mock

import pytest

from services.task_execution.host_action import PROTOCOL, RECORD, _record, _resolve


IDENTITY = ('user', 'org', 'conversation', 'task', 'turn', 'input')
NEW = {PROTOCOL: 1, 'actor': True, 'channel': 'web'}


@pytest.mark.parametrize('first', [None, 'read', 'partial_read', 'explain'])
def test_reclaim_and_same_input_changes_never_relax(first):
    cursor = Mock()
    limit, saved = _resolve(cursor, NEW, IDENTITY, first, fresh=True)
    assert limit == first and saved['first'] == (first or 'unbounded')
    row = {**NEW, RECORD: saved, 'agent_resume_sequence': 3, '_tool_confirmation_windows': {}}
    assert _resolve(cursor, row, IDENTITY, None, fresh=False) == (first, None)
    limit, tighter = _resolve(cursor, row, IDENTITY, 'explain', fresh=False)
    assert limit == 'explain'
    row[RECORD] = tighter or saved
    assert _resolve(cursor, row, IDENTITY, 'read', fresh=False) == ('explain', None)
    assert _resolve(cursor, row, IDENTITY, None, fresh=False) == ('explain', None)


def test_old_and_damaged_protocols_are_distinct():
    cursor = Mock()
    assert _resolve(cursor, {}, IDENTITY, None, fresh=False) == (None, None)
    assert _resolve(cursor, NEW, IDENTITY, None, fresh=False) == ('explain', None)
    record = _record(IDENTITY, 'read', 'read')
    for bad in [{RECORD: record}, {**NEW, PROTOCOL: True, RECORD: record},
                {**NEW, RECORD: None}, {**NEW, RECORD: dict(record, version=True)},
                {**NEW, RECORD: dict(record, ceiling='unbounded')},
                {**NEW, RECORD: _record(IDENTITY, 'read', 'unbounded')}]:
        assert _resolve(cursor, bad, IDENTITY, None, fresh=False) == ('explain', None)
    for index in range(len(IDENTITY)):
        wrong = list(IDENTITY)
        wrong[index] = 'other'
        assert _resolve(cursor, {**NEW, RECORD: record}, wrong, None, fresh=False) == ('explain', None)


@pytest.mark.parametrize('kind', ['scheduled', 'video', 'image'])
def test_continuation_rebinds_only_verified_same_input_source(kind):
    cursor = Mock()
    saved = _record(IDENTITY, 'read', 'read')
    original = {**NEW, RECORD: saved}
    cursor.fetchone.return_value = {'delivery_context': original}
    derived = dict(original, input_kind='agent_task_continuation', source_owner_task_id='task',
                   logical_task_id='task', source_kind=kind)
    child = (*IDENTITY[:3], 'child', *IDENTITY[4:])
    limit, rebound = _resolve(cursor, derived, child, None, fresh=False)
    assert limit == 'read' and rebound == _record(child, 'read', 'read')
    assert cursor.execute.call_args.args[1] == ('task', 'user', 'org', 'conversation', 'turn', 'input')
    cursor.fetchone.return_value = None
    assert _resolve(cursor, derived, child, None, fresh=False) == ('explain', None)
    assert _resolve(cursor, {**derived, RECORD: rebound}, child, None, fresh=False) == ('read', None)
    assert _resolve(cursor, dict(derived, input_kind='agent_task_followup'), child, None, fresh=False) == ('explain', None)
