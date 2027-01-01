"""The same public, message-scoped observations reach model history and explicit reads."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from services.handlers.chat import content_tools
from services.handlers.chat_context.history_loader import _row_to_oai_messages
from services.handlers.chat_context.history_outcomes import archived_outcome_content, tool_history_page
from services.tools import build_legacy_catalog
from services.tools.model_contracts import offered_argument_error
from tests.test_catalog_usage_24 import lookup
from tests.test_tool_policy import context

MODE = dict(list_tool_steps=True)


def step(key, **extra):
    return dict(type='tool_step', tool_name='example', tool_call_id=key, status=extra.pop('status', 'completed'),
                input='private input', output='private output', code='private code', **extra)


def row(*steps):
    return dict(id=str(uuid4()), role='assistant', context_revision=7, created_at='2026-12-31T16:10:00Z',
                content=list(steps), status='completed')


def test_projection_survives_archiving_without_inventing_success_or_replaying_content():
    message = row(step('a', status='error', execution_status='not_started', elapsed_ms=0,
                       error_category='arguments'), step('b', elapsed_ms=19), step('c', status='running'),
                  step('d', business_facts=dict(dispatch='started', business_status='success', coverage='complete'),
                       resolves_tool_call_ids=['a', 'outside']))
    messages, _ = _row_to_oai_messages(message, 0)
    archived = archived_outcome_content(messages[0]['content'])
    group, = tool_history_page([message], selected=True, offset=0)['tool_history']
    assert group['created_at'] == '2027-01-01T00:10:00+08:00'
    assert group['message_id'] in archived and group['created_at'] in archived
    assert 'private' not in archived and 'outside' not in archived
    a, b, d = group['steps']
    assert [s['step_index'] for s in (a, b, d)] == [1, 2, 3]
    assert a['state'] == 'not_dispatched' and a['elapsed_ms'] == 0 and a['error_category'] == 'arguments'
    assert b['state'] == 'returned' and b['business_status'] == 'unknown'
    assert d['business_status'] == 'success' and d['resolves_tool_call_ids'] == ['a']
    for item in group['steps']:
        assert json.dumps(item, ensure_ascii=False) in archived


@pytest.mark.parametrize('date', [None, 'bad', '2027-01-01T23:00:00'])
def test_missing_date_duplicate_attempt_and_restricted_receipts(date):
    message = row(step('a', status='error', error_category='private'),
                  step('a', status='error', business_facts={'restricted': True},
                       error_category='arguments', elapsed_ms=40),
                  step('c', resolves_tool_call_ids=['a'], business_facts=dict(
                      dispatch='started', business_status='success', coverage='complete')))
    message.update(created_at=date, generation_params={'tool_digest': {'version': 2, 'tools': [
        {'name': 'example', 'call_id': 'a', 'state': 'not_dispatched'}]}})
    group, = tool_history_page([message], selected=False, offset=0)['tool_history']
    assert 'created_at' not in group and 'resolves_tool_call_ids' not in str(group)
    assert 'elapsed_ms' not in str(group) and 'error_category' not in str(group)
    assert group['steps'][0]['state'] == 'unknown'  # Shared restricted ID cannot attest business state.
    assert 'private' not in str(group)


def test_visible_read_schema_and_catalog_preserve_valid_and_invalid_forms():
    tools = content_tools.model_tools(content_tools.SCHEMAS)
    fn = next(t['function'] for t in tools if t['function']['name'] == content_tools.READ)
    params = fn['parameters']
    page = lookup(build_legacy_catalog(), content_tools.READ, offers={content_tools.READ: fn})
    assert page['example_status'] == 'verified' and page['examples']['valid'] == MODE
    assert page['parameters'] == params and 'list_tool_steps' in fn['description']
    message = str(uuid4())
    for args in (MODE, dict(MODE, message_id=message), dict(MODE, message_id=message, step_offset=4)):
        assert not offered_argument_error(content_tools.READ, args, params, public=True)
    for args in (dict(MODE, list_images=True), dict(MODE, text_exact='x'), dict(MODE, step_offset=1),
                 dict(MODE, message_id=message, step_offset=-1), dict(list_tool_steps=False),
                 page['examples']['invalid']['arguments']):
        assert offered_argument_error(content_tools.READ, args, params, public=True)


def test_read_checks_identity_and_frozen_scope_before_paging():
    ctx = context(org_id=None)
    message = row(*(step(str(i)) for i in range(26)))
    db = MagicMock()
    queries = {}
    for name, data in (
        ('conversations', dict(user_id='actor', org_id=None)),
        ('tasks', dict(user_id='actor', org_id=None, conversation_id='conversation', base_context_revision=9)),
        ('messages', [message]),
    ):
        query = queries[name] = MagicMock()
        for method in ('eq', 'is_', 'in_', 'lte', 'select', 'order', 'limit', 'single', 'maybe_single'):
            getattr(query, method).return_value = query
        query.execute.return_value = SimpleNamespace(data=data)
    db.table.side_effect = queries.__getitem__

    def read(args, actor=ctx):
        return content_tools.source_text(db, 'task', actor, args)['tool_history'][0]

    first = read(MODE)
    assert first['next_step_offset'] == 4 and first['has_more']
    query = queries['messages']
    query.eq.assert_any_call('conversation_id', 'conversation')
    query.eq.assert_any_call('status', 'completed')
    query.eq.assert_any_call('message_kind', 'conversation')
    query.is_.assert_called_with('org_id', 'null')
    query.lte.assert_called_with('context_revision', 9)
    query.limit.assert_called_with(8)
    query.order.assert_called_with('context_revision', desc=True)
    selected = dict(MODE, message_id=message['id'])
    page = read(dict(selected, step_offset=4))
    assert 'recency_rank' not in page
    assert page['next_step_offset'] == 24 and len(page['steps']) == 20
    query.eq.assert_any_call('id', message['id'])
    tail = read(dict(selected, step_offset=24))
    assert not tail['has_more'] and tail['steps'][0]['step_index'] == 25
    with pytest.raises(PermissionError):
        read(MODE, context(personal_context_allowed=False))
    with pytest.raises(ValueError):
        read(dict(MODE, step_offset=1))
    query.execute.return_value.data = []
    with pytest.raises(PermissionError):
        read(selected)
    queries['tasks'].execute.return_value.data['conversation_id'] = 'other'
    with pytest.raises(PermissionError):
        read(MODE)


def test_adjacent_messages_never_share_positions_failures_or_corrections():
    success = dict(dispatch='started', business_status='success', coverage='complete')
    recent = row(*(step(str(i), business_facts=success, resolves_tool_call_ids=['old']) for i in range(4)))
    prior = row(step('0'), step('1'), step('old', status='error', error_category='private'),
                step('3'), step('4'), step('5'))
    prior.update(created_at='2026-12-31T15:59:59Z', context_revision=6)
    reply = tool_history_page([recent, prior], selected=False, offset=0)
    current, previous = reply['tool_history']
    assert current['recency_rank'] == 1 and previous['recency_rank'] == 2
    assert current['steps'][0]['step_index'] == previous['steps'][0]['step_index'] == 1
    assert '最近不代表用户所指' in reply['notice']
    assert current['created_at'][:10] == '2027-01-01' and previous['created_at'][:10] == '2026-12-31'
    assert current['message_id'] != previous['message_id']
    assert not current['has_more'] and previous['next_step_offset'] == 4
    assert [s['step_index'] for s in current['steps']] == [1, 2, 3, 4]
    assert all(s['business_status'] == 'success' and 'resolves_tool_call_ids' not in s for s in current['steps'])
    failure, = (s for s in previous['steps'] if s['state'] == 'error')
    assert failure['step_index'] == 3 and 'error_category' not in failure
    assert content_tools.TOOL_HISTORY_SCOPE in reply['notice']
    for message in (recent, prior):
        rendered = _row_to_oai_messages(message, 0)[0][0]['content']
        assert 'context_revision 越大越新' in rendered and 'recency_rank' not in rendered
        assert message['id'] in rendered and content_tools.TOOL_HISTORY_SCOPE in archived_outcome_content(rendered)


@pytest.mark.parametrize('execution', ['accepted', 'partial'])
def test_restricted_step_does_not_disclose_execution_or_matched_digest(execution):
    message = row(step('hidden', execution_status=execution, business_facts={
        'business_status': 'success', 'restricted': True, 'coverage': 'complete'}))
    message['generation_params'] = {'tool_digest': {'version': 2, 'tools': [
        {'name': 'example', 'call_id': 'hidden', 'state': execution}]}}
    group, = tool_history_page([message], selected=False, offset=0)['tool_history']
    assert group['overview']['counts'] == {'状态未知': 1}
    assert group['steps'][0]['state'] == group['steps'][0]['business_status'] == 'unknown'
    history = _row_to_oai_messages(message, 0)[0][0]['content']
    assert execution not in history and '状态未知' in history
    from services.handlers.chat_context.history_loader import _append_tool_digest
    message['generation_params']['tool_digest']['tools'] *= 2
    rendered = [{'role': 'assistant', 'content': history}]
    _append_tool_digest(rendered, message)
    assert rendered[0]['content'] == history


def test_overview_counts_unpaged_steps_and_separates_partial_results():
    message = row(*(step(str(i), business_facts={'business_status': 'success', 'coverage': 'complete'})
                    for i in range(4)), step('partial', business_facts={
                        'business_status': 'success', 'coverage': 'partial'}), step('failed', status='error'))
    group, = tool_history_page([message], selected=False, offset=0)['tool_history']
    assert len(group['steps']) == 4 and group['has_more']
    assert group['overview'] == {'total': 6, 'counts': {'业务成功': 4, '业务成功，仅部分覆盖': 1, '调用失败': 1}}
    history = _row_to_oai_messages(message, 0)[0][0]['content']
    assert '业务成功，仅部分覆盖' in history and '调用已返回' not in history


@pytest.mark.parametrize('category,coverage,valid', [
    ('arguments', 'unknown', True), ('arguments', 'complete', True),
    ('arguments', 'partial', False), ('access', 'unknown', False), ('access', 'complete', False),
])
def test_argument_correction_is_scoped_to_verified_rejection(category, coverage, valid):
    prior = step('bad', status='error', execution_status='not_started', error_category=category,
                 business_facts=dict(dispatch='not_started', business_status='not_started',
                                     coverage='unknown', submission_state='not_dispatched'))
    current = step('fixed', resolution_kind='arguments', resolves_tool_call_ids=['bad'],
                   business_facts=dict(dispatch='started', business_status='success', coverage=coverage))
    group, = tool_history_page([row(prior, current)], selected=True, offset=0)['tool_history']
    correction = group['steps'][1]
    assert correction['coverage'] == coverage
    assert ('resolution_kind' in correction) is valid
    assert ('resolves_tool_call_ids' in correction) is valid
    if valid:
        assert correction['resolution_kind'] == 'arguments'
        assert correction['resolves_tool_call_ids'] == ['bad']
        assert '参数已纠正' in str(group['overview'])


def test_catalog_and_host_controls_share_visible_history_without_granting_tools():
    """Exercise real catalog names through both projections, including cold-page boundaries."""
    from services.task_execution.request_resolution import RESPOND
    from services.tools import ToolPolicy
    from services.tools.legacy import LegacyAdvertisement
    from tests.test_checked_tool_examples import controls

    registry = build_legacy_catalog()
    names = {s.name for s in registry.specs() if s.domain in {'general', 'shared'}}
    names.update(f['name'] for f in controls())
    names.add(RESPOND)
    records = [dict(step(f'call-{i}', business_facts={'business_status': 'success'}),
                    tool_name=name) for i, name in enumerate(sorted(names))]
    message = row(*records)
    rendered = _row_to_oai_messages(message, 0)[0][0]['content']
    seen = []
    offset = 0
    while True:
        group, = tool_history_page([message], selected=True, offset=offset)['tool_history']
        assert group['overview']['total'] == len(records)
        for item in group['steps']:
            assert item['business_status'] == 'success'
            assert item['call_id'] == records[len(seen)]['tool_call_id']
            assert json.dumps(item['tool_name']) in rendered
            seen.append(item['tool_name'])
        if not group['has_more']:
            break
        offset = group['next_step_offset']
        assert offset == len(seen) and 0 < offset < len(records)
    assert seen == sorted(names)
    assert 'private' not in rendered
    denied = registry.resolve(context(authorized_tool_names=frozenset()), policy=ToolPolicy(registry),
                              advertisement=LegacyAdvertisement(registry=registry), discovered_names=seen)
    assert not denied.advertised_schemas()
