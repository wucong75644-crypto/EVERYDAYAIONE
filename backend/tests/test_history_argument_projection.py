"""History projects rejected syntax without turning it into a valid call."""
import copy
import json

import pytest

from services.task_execution.image_reference_catalog import ImageReferences, RejectedSyntax
from tests.test_image_reference_catalog import snapshot


def history(name, raw, receipt):
    return [{'role': 'assistant', 'tool_calls': [{'id': 'same', 'type': 'function',
             'function': {'name': name, 'arguments': raw}}]},
            {'role': 'tool', 'tool_call_id': 'same', 'content': json.dumps(receipt)}]


@pytest.mark.parametrize('name', ['save_task_text', 'file_search'])
@pytest.mark.parametrize('raw', [
    '{"k":"private","k":"override"}', '{"k":"private","n":NaN}',
    json.dumps('{"k":"private"}'), '{"k":"private",}',
    '{"k":' + '[' * 600 + '"private"' + ']' * 600 + '}',
])
def test_syntax_receipt_preserves_pair_and_offsets_without_reparse(name, raw, monkeypatch):
    refs = ImageReferences(snapshot())
    issue = {'path': '$', 'reason': 'invalid', 'character_offset': 2, 'utf8_byte_offset': 2}
    receipt = {'ok': False, 'submission_state': 'not_dispatched', 'issues': [issue],
               'code': 'CONTENT_OBJECT_INVALID' if name == 'save_task_text' else 'MODEL_TOOL_ARGUMENTS_INVALID'}
    source = history(name, raw, receipt)
    entry = source[0]['tool_calls'][0]
    entry['function'] = RejectedSyntax(entry['function'])
    before = copy.deepcopy(source)
    loads = json.loads

    def checked(value, *args, **kwargs):
        assert value != raw
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', checked)
    wire = refs.messages(source)
    call = wire[0]['tool_calls'][0]
    assert call['id'] == wire[1]['tool_call_id']
    assert loads(wire[1]['content']) == receipt
    assert 'private' not in str(wire) and 'override' not in str(wire)
    assert not isinstance(loads(call['function']['arguments']), dict)
    assert source == before


def test_legacy_history_and_repeated_ids_are_independent():
    data = snapshot()
    refs = ImageReferences(data)
    reference = data['requests'][0]['images'][0]['reference']
    source = history('read', '{"k":1,"k":2}', {}) + history('read', json.dumps(reference), {})
    wire = refs.messages(source)
    assert wire[0]['tool_calls'][0]['function']['arguments'] == 'null'
    visible = json.loads(wire[2]['tool_calls'][0]['function']['arguments'])
    assert refs.decode(visible) == reference and 'image_ref' in visible


def test_tool_body_cannot_suppress_valid_draft_or_reuse_stale_rejection():
    receipt = {'submission_state': 'not_dispatched', 'code': 'MODEL_TOOL_ARGUMENTS_INVALID',
               'issues': [{'character_offset': 2, 'utf8_byte_offset': 2}]}
    draft = '{ "document": {"title":"用户正文"} }'
    source = history('save_task_text', draft, receipt)
    entry = source[0]['tool_calls'][0]
    refs = ImageReferences(snapshot())
    assert refs.messages(source)[0] == source[0]
    entry['function'] = RejectedSyntax({'name': 'save_task_text', 'arguments': 'broken'})
    entry['function']['arguments'] = draft
    assert refs.messages(source)[0] == source[0]
    assert refs.messages(json.loads(json.dumps(source)))[0] == source[0]


def test_rejected_save_explains_hidden_input_without_revealing_it():
    from services.task_execution.reference_boundary import ArgumentSyntaxError, ModelReferenceBoundary

    raw = '{"document":{"items":[{"text":"private"} }'
    with pytest.raises(json.JSONDecodeError) as invalid:
        json.loads(raw)
    error = ArgumentSyntaxError(raw, invalid.value, 'save_task_text')
    offered = {'name': 'save_task_text', 'parameters': {'type': 'object', 'properties': {
        'document': {'type': 'object', 'properties': {'items': {'type': 'array'}}}}}}
    feedback = ModelReferenceBoundary(ImageReferences(snapshot())).repair(error, offered, projected=True)
    assert feedback['submission_state'] == 'not_dispatched'
    assert feedback['recovery'] == {'action': 'repair_arguments', 'original_arguments_visible': False}
    assert feedback['issues'][0]['character_offset'] == invalid.value.pos
    assert 'null' in feedback['message'] and '核实原稿和版本' in feedback['message']
    assert 'private' not in str(feedback)
