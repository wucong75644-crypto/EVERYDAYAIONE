"""A rejected choice can identify a field without authorizing any new operation."""
import json

import pytest

from services.adapters.types import StreamChunk, ToolCallDelta
from services.task_execution import content_objects as co
from services.tools.argument_validation import _issues
from tests.test_content_objects import run_content_loop
from tests.test_multi_method_binding import writers
from tests.test_prompt_items_delivery import TEXTS, delivery_document, prompt_case
from tests.test_save_continuation import continuation_for


def choice(tag, payload_type):
    return {'type': 'object', 'required': ['kind', 'payload'], 'additionalProperties': False,
            'properties': {'kind': {'const': tag}, 'payload': {'type': payload_type}}}


def test_diagnostics_do_not_expand_repair_scope_or_echo_rejected_values():
    schema = {'oneOf': [choice(1, 'integer'), choice(True, 'string')]}
    seen = []
    issues = _issues({'kind': 1, 'payload': 'private value'}, schema, on_issue=seen.append)
    assert issues == [{'path': '$.payload', 'reason': '类型必须为 integer'}]
    assert seen == [()]
    assert not _issues({'kind': True, 'payload': 'valid'}, schema)


@pytest.mark.parametrize('data', [
    {'kind': 'missing', 'payload': 'value'}, {'payload': 3},
    {'kind': 'shared', 'payload': {}}, {'kind': 'shared', 'payload': 'value'},
])
def test_ambiguous_or_unknown_choice_does_not_guess(data):
    schema = {'oneOf': [choice('shared', 'string'), choice('shared', 'string')]}
    assert _issues(data, schema) == [{'path': '$', 'reason': '必须且只能选择一种参数形式'}]


async def test_multiple_methods_truncated_then_misplaced_options_then_corrected():
    runtime, prepared, handler, request = await prompt_case()
    runtime.skill_runtime, _ = await writers()
    raw = json.dumps({'document': delivery_document(TEXTS[:2])}, ensure_ascii=False)
    prefix = raw[:raw.index('不改变扣带') + 3]
    rounds = 0

    async def model(**kwargs):
        nonlocal rounds
        rounds += 1
        assert rounds <= 3
        if rounds == 1:
            wire = prefix
        else:
            receipt = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role'] == 'tool'))
            proposal = continuation_for(runtime, request)
            patches = proposal['continuation']['patches']
            patches.insert(1, {'op': 'set', 'path': '/method_skill_id', 'value': 'second'})
            if rounds == 2:
                assert receipt['issue_scope'] == 'original_draft'
                assert any(i['path'] == '$.method_skill_id' for i in receipt['recovered_issues'])
                patches[2]['options'] = {'resolution': '1K'}
            else:
                assert receipt['issue_scope'] == 'current_submission'
                assert receipt['recovered_issues'] == []
                assert [i['path'] for i in receipt['issues']] == ['$.continuation.patches[2].options']
                assert 'op、path、value' in receipt['issues'][0]['reason']
                patches[2]['value'][0]['options'] = {'resolution': '1K'}
            wire = json.dumps(proposal, ensure_ascii=False)
        yield StreamChunk(tool_calls=[ToolCallDelta(index=0, id='draft', name=co.SAVE, arguments_delta=wire)])
        yield StreamChunk(finish_reason='length' if rounds == 1 else 'tool_calls')

    await run_content_loop(runtime, prepared, handler, request, model)
    assert rounds == 3
    artifact, = co.objects(runtime.task_execution_state)
    assert artifact.image_method.skill_key == 'second'
    document = co.ContentRecord.model_validate_json(artifact.inline_text).document
    assert [row.blocks[0].text for row in document.items] == TEXTS[:2]
    assert document.items[1].options['resolution'] == '1K'
    handler._execute_tool_calls.assert_not_awaited()


def test_single_projected_branch_preserves_details_not_repair_authority():
    array = {'type': 'array', 'items': {'oneOf': [choice(1, 'integer'), choice(2, 'string')]}}
    schema = {'type': 'object', 'properties': {'ops': {'anyOf': [array]}}}
    seen = []
    payload = {'ops': [{'kind': 1, 'payload': 'private marker'}]}
    issues = _issues(payload, schema, on_issue=seen.append)
    assert [row['path'] for row in issues] == ['$.ops[0].payload']
    assert seen == [('ops',)] and 'private marker' not in str(issues)
    assert not _issues({'ops': [{'kind': 1, 'payload': 2}]}, schema)
    schema['properties']['ops']['anyOf'].append({'type': 'object'})
    assert [row['path'] for row in _issues(payload, schema)] == ['$.ops']


def test_revision_explicitly_maps_read_ids_to_existing_block_operations():
    from services.task_execution.content_block_contract import save_schema
    branches = save_schema()['function']['parameters']['$defs']['BlockOperation']['oneOf']
    for branch in branches:
        if branch['properties']['op']['const'] == 'add':
            assert 'block_id' not in branch['properties']
        else:
            assert 'block_id' in branch['required']
            assert 'blocks[].id' in branch['properties']['block_id']['description']
