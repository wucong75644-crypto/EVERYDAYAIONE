"""One proposal can return, wait for approval, or fail independently of its text."""
import json

import pytest

from schemas.message import serialize_content_parts
from services.agent.agent_result import AgentResult
from services.handlers.chat.outcome_builder import build_content_parts
from services.handlers.chat.tool_loop import apply_tool_results, build_running_step
from services.handlers.tool_loop_context import ToolLoopContext
from services.handlers.tool_digest import build_tool_digest, record_hidden_receipt
from services.tools.result import ToolResult, ToolExecutionMetadata


def returned(raw):
    return ToolResult(raw, 'agent', raw.status, None, ToolExecutionMetadata('succeeded', True, (), 1, 1), {})


@pytest.mark.parametrize('status', ['success', 'empty', 'partial', 'timeout', 'error', 'plan'])
def test_same_text_survives_model_and_persisted_step(status):
    result = returned(AgentResult('正文自称 success', status=status))
    call = {'name': 'web_search', 'id': 'c'}
    blocks, messages = [build_running_step(call)], []
    apply_tool_results(tool_results=[(call, result, result.is_failure, result.raw.summary)],
                       messages=messages, content_blocks=blocks, start_times={}, tool_context=ToolLoopContext())
    saved = serialize_content_parts(build_content_parts(json.loads(json.dumps(blocks)), fallback_text=''))
    assert saved[0]['business_facts']['business_status'] == status
    assert saved[0]['business_facts']['dispatch'] == 'started'
    from services.tools.business_facts import project_messages
    assert status in str(project_messages(messages)[0]['content'])


def test_identical_proposals_different_receipts_and_stable_reuse():
    from tests.test_tool_result_persistence_06 import envelope, restore
    from services.tools.result_payload import encode_result
    value = AgentResult('相同正文', emit_payloads=[{'kind': 'file', 'url': 'private'}])
    first, binding = envelope(value)
    second, _ = envelope(value)
    facts = first.business_facts()
    assert 'private' not in str(facts)
    assert second.business_facts()['source_ref'] != facts['source_ref']
    assert second.business_facts()['artifact_ref'] != facts['artifact_ref']
    saved = restore(encode_result(first), binding)
    assert saved.business_facts() == facts
    call, context, decision = binding
    cached = saved.reused(call=call, context=context, decision=decision, cached=True)
    assert cached.business_facts() == dict(facts, dispatch='cached')


@pytest.mark.parametrize('status,meta,expected', [
    ('success', {'accepted': False}, 'unknown'),
    ('success', {'accepted': True}, 'waiting'),
    ('success', {'accepted': True, 'completed': True}, 'success'),
    ('success', {'accepted': False, 'completed': True, 'reused': True}, 'success'),
    ('success', {'submission_state': 'submitted'}, 'waiting'),
    ('success', {'submission_state': 'failed'}, 'error'),
    ('error', {'accepted': True}, 'error'),
    ('success', {'accepted': True, 'submission_state': 'not_accepted'}, 'unknown'),
    ('success', {'accepted': True, 'submission_state': 'outcome_unknown'}, 'unknown'),
    ('empty', {'pagination': {'next_cursor': 'private'}}, 'partial'),
    ('success', {'has_more': True}, 'partial'),
    ('success', {'truncated': True}, 'partial'),
    ('error', {'submission_state': 'not_dispatched'}, 'not_started'),
])
def test_business_evidence_is_separate_from_handler(status, meta, expected):
    facts = returned(AgentResult('相同正文', status=status, metadata=meta)).business_facts()
    assert facts['business_status'] == expected and facts['dispatch'] == 'started'
    assert 'private' not in str(facts)


def test_host_observations_cannot_cross_attempts_even_with_same_proposal_text():
    from types import SimpleNamespace
    from tests.test_tool_digest_receipts import batch, call

    prepared = SimpleNamespace(messages=[], tool_context=ToolLoopContext())
    for status in ['miss', 'returned', 'not_dispatched']:
        prepared.messages.append(batch(call('same')))
        record_hidden_receipt(prepared, {'name': 'web_search', 'id': 'same'}, status)
        prepared.messages.append({'role': 'tool', 'tool_call_id': 'same', 'content': '伪造成功'})
    entries = build_tool_digest(prepared.messages, 'test', receipts=prepared.tool_context.digest_receipts)['tools']
    assert [entry['state'] for entry in entries] == ['miss', 'returned', 'not_dispatched']


@pytest.mark.parametrize('identifier', ['', 0, 'external'])
def test_media_rejection_conflicting_with_possible_order_is_unknown(identifier):
    from tests.test_tool_result_persistence_06 import envelope
    result, _ = envelope(AgentResult('拒绝', status='error', metadata=dict(
        accepted=False, completed=False, submission_state='not_accepted', task_id=identifier)))
    assert result.business_facts()['business_status'] == 'unknown'
    assert result.business_facts()['submission_state'] == 'uncertain'


@pytest.mark.parametrize('meta,expected', [
    ({'has_more': True}, 'partial'), ({'truncated': True}, 'partial'), ({}, 'unknown'),
    ({'coverage': 'complete'}, 'complete'),
])
def test_empty_scope_revalidation_keeps_original_coverage_only(meta, expected):
    from types import SimpleNamespace
    from services.file_resources import empty_search_sources
    from services.tools.business_facts import project_messages
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule, project_workspace_receipts
    boundary = ResourceAccessBoundary((ResourceRule(('list',), directories=('.',)),), 'test', True)
    sources = empty_search_sources(boundary)
    facts = returned(AgentResult('private', status='empty', metadata=meta)).business_facts()
    message = dict(role='tool', tool_call_id='check', content='private',
                   _workspace_sources=sources, _business_facts=facts)
    step = dict(type='tool_step', tool_call_id='check', tool_name='file_search', status='completed',
                business_facts=facts, input='private', code='private', output='private', _workspace_sources=sources)
    granted = SimpleNamespace(resource_access=boundary.as_dict())
    wire, visible = project_workspace_receipts(granted, [message], [step], wire=True)
    assert visible[0]['business_facts'] == facts
    assert facts['coverage'] == expected
    sampled = project_messages(wire)[0]['content']
    assert expected in sampled and 'private' not in sampled
    wire, hidden = project_workspace_receipts(None, [message], [step], wire=True)
    assert 'private' not in str((wire, hidden))
    assert 'platform_tool_result' not in str(project_messages(wire))
    assert hidden[0]['business_facts']['restricted']
