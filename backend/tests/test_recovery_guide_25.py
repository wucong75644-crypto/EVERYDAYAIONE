"""Public error identity is not evidence of a dispatch outcome."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from services.handlers.chat import tool_argument_repairs as repairs
from services.tools import build_legacy_catalog
from services.tools.definitions.recovery import recovery_guide
from tests.test_catalog_usage_24 import actor, lookup, offered
from tests.tool_context_test_utils import parse_json_tool_content
from tests.test_consumed_dispatch import (
    DISCOVER, SCHEMAS, CollectingExecutionSink, _execute_tools, attempt, call, consumed_functions,
)


@pytest.fixture
def web():
    return lookup(build_legacy_catalog(), 'web_search')


def receipt(state='not_dispatched', code=repairs.INVALID, **changes):
    return dict(code=code, submission_state=state, issues=[{'path': '$.q'}], **changes)


@pytest.mark.parametrize('status,phrase', [
    ('acceptance_unknown', '受理未知'), ('outcome_unknown', '最终结果未知'),
    ('accepted', '已受理'), ('uncertain', '不确定'), ('partial', '部分完成'),
    ('not_accepted', '未受理'), ('confirmation_required', '确认'), ('failed', '失败'),
])
def test_submission_state_takes_precedence_over_code(web, status, phrase):
    page = recovery_guide(web, repairs.INVALID, receipt(status, private='NEVER_ECHO'))
    assert page['matched'] and page['submission_state'] == status and phrase in page['guidance']
    assert 'examples' not in page and 'NEVER_ECHO' not in str(page) and 'parameters' not in page
    if 'unknown' in status:
        assert '无可核实' in page['guidance'] and '不要重复' in page['guidance']


@pytest.mark.parametrize('name,available', [('generate_image', True), ('generate_image', False), ('web_search', True)])
def test_only_a_verified_image_lookup_is_described(name, available):
    code = 'TOOL_OUTCOME_UNKNOWN'
    proof = receipt('outcome_unknown', code, lookup_available=available, task_id='secret')
    page = recovery_guide(dict(tool=name, status='ready'), code, proof)
    assert ('image_task_status' in page['guidance']) == (available and name == 'generate_image')
    assert 'secret' not in str(page) and 'examples' not in page


@pytest.mark.parametrize('proof', [None, receipt('new_state'), receipt(handler_started=True),
                                   receipt(code='TOOL_EXECUTION_FAILED')])
def test_unknown_or_conflicting_receipt_has_no_specific_case(web, proof):
    page = recovery_guide(web, repairs.INVALID, proof)
    assert not page['matched'] and 'examples' not in page and 'submission_state' not in page


def test_verified_case_requires_actual_field_and_live_allowance(web):
    proof = receipt(remaining=1)
    before = deepcopy((proof, web))
    page = recovery_guide(web, repairs.INVALID, proof)
    assert page['examples'] == web['examples'] and page['example_status'] == 'verified'
    assert (proof, web) == before
    for change in ({'remaining': 0}, {'issues': [{'path': '$.private'}]}, {'recovery': {'action': 'stop'}}):
        assert 'examples' not in recovery_guide(web, repairs.INVALID, {**proof, **change})
    assert 'examples' not in recovery_guide(dict(web, status='hosted'), repairs.INVALID, proof)


@pytest.mark.parametrize('name,code,state,phrase', [
    ('file_analyze', 'RESOURCE_TYPE_UNSUPPORTED', 'not_started', '格式不支持'),
    ('file_analyze', 'RESOURCE_NOT_FOUND', 'not_started', '目标已失效'),
    ('file_analyze', 'RESOURCE_CHANGED', 'not_started', '版本'),
    ('file_analyze', 'RESOURCE_ACTION_DENIED', 'not_started', '授权'),
    ('file_analyze', 'TOOL_EXECUTION_FAILED', 'failed', '无可合并明细'),
    ('save_task_text', 'CONTENT_OBJECT_INVALID', 'not_dispatched', '未知字段'),
    ('code_execute', 'TOOL_NOT_OFFERED', 'not_dispatched', '本轮实际提供'),
    ('manage_scheduled_task', 'TOOL_CONFIRMATION_REQUIRED', 'not_started', '确认'),
    ('generate_image', repairs.EXHAUSTED, 'not_dispatched', '次数已用完'),
])
def test_only_public_facts(name, code, state, phrase):
    page = recovery_guide(dict(tool=name, status='ready'), code, receipt(state, code))
    assert phrase in page['guidance'] and 'examples' not in page
    if name == 'file_analyze' and state == 'failed':
        assert '实际读取失败' in page['guidance'] and '不能断言' in page['guidance']


@pytest.mark.parametrize('code', ['RESOURCE_TYPE_UNSUPPORTED', 'RESOURCE_CHANGED', 'UNREVIEWED_CODE'])
def test_no_reflection_of_unmatched_code_or_raw_diagnostics(web, code):
    page = recovery_guide(web, code, receipt(code=code, message='secret'))
    assert not page['matched'] and 'secret' not in str(page) and code not in str(page)


@pytest.mark.parametrize('bad_help', [False, True])
async def test_image_budget_with_help_on_last_sample(monkeypatch, bad_help):
    from tests.test_chat_request_updates import setup

    runtime, prepared, handler, request = setup()
    registry = build_legacy_catalog()
    ctx = actor()
    monkeypatch.setattr('services.handlers.chat.execution_engine.current_tool_context', AsyncMock(return_value=ctx))
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    prepared.content_controls_available = True
    image = 'generate_image'
    wire = offered(registry, image, ctx)
    prepared.content_visible_tools = {image: wire}
    prepared.consumed_attempt, _ = await attempt([SCHEMAS[0], {'type': 'function', 'function': wire}])
    handler._execute_tool_calls = AsyncMock()
    args = dict(mode='recovery', tool=image, error_code=repairs.INVALID)
    if bad_help:
        args['submission_state'] = 'not_dispatched'

    async def run(*calls):
        await _execute_tools(runtime=runtime, prepared=prepared, handler=handler, request=request, blocks=[],
            turn=0, turn_text='', model_offer=consumed_functions(prepared.consumed_attempt),
            next_model_round=1, previewed_call_ids=set(), cancellation_event=runtime.cancellation_event,
            sink=CollectingExecutionSink(), calls=list(calls))

    for index in range(repairs.LIMIT):
        previous = deepcopy(runtime.checkpoint_base.get(repairs.KEY))
        await run(call(DISCOVER, args, f'help-{index}'))
        assert previous == runtime.checkpoint_base.get(repairs.KEY)
        batch = [call(image, {'unsupported': True}, f'bad-{index}')]
        if index == repairs.LIMIT - 1:
            batch.append(call(DISCOVER, args, 'mixed'))
        await run(*batch)
        assert repairs.remaining(runtime, request, image) == repairs.LIMIT - index - 1
    responses = {m['tool_call_id']: parse_json_tool_content(m['content']) for m in prepared.messages if m.get('tool_call_id')}
    for key in ('help-0', 'mixed'):
        if bad_help:
            assert responses[key]['code'] == repairs.INVALID
        else:
            assert responses[key]['mode'] == 'recovery' and responses[key]['ok']
    assert responses['bad-2']['code'] == repairs.EXHAUSTED
    assert repairs.stopped(runtime, request)
    handler._execute_tool_calls.assert_not_awaited()
