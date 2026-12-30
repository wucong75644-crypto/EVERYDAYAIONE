"""A sampled public success cannot stand in for a changed or native check."""
import json
from unittest.mock import Mock

import pytest

from services.task_execution import pending_batch
from services.tools import ToolCall
from services.tools.argument_validation import ProposalArguments, ToolArgumentValidationError
from tests.test_chat_request_updates import setup
from tests.test_image_argument_correction import enabled
from tests.test_tool_execution import context, stack


@pytest.mark.parametrize("changed", [True, 1.0])
def test_withdrawal_requires_current_nested_types(changed):
    runtime, _, _, request = setup()
    field = {'type': 'integer'}
    parameters = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': field}}}
    offers = {'example': {'parameters': parameters}}
    call = dict(id='same', name='example', arguments=json.dumps({'items': [1]}))
    proposal = ProposalArguments([call])

    def sample():
        return pending_batch.sampled_proposals(runtime, request, [call], 'revision', offers,
                                               proposal_arguments=proposal)

    assert 'same' in sample()
    field['type'] = 'string'
    assert not sample()
    field['type'] = 'integer'
    call['arguments'] = json.dumps({'items': [changed]})
    assert not sample()


async def test_injected_callback_cannot_bypass_native_image_contract(enabled):
    service, _, business = stack("generate_image")
    ctx = context(permission_mode="auto", feature_flags={"chat_image_async_enabled": True})
    fake_success = Mock(return_value=None)
    call = ToolCall("bad", "generate_image", {"prompt": "exact", "format": "PNG"})
    result = await service.execute(call, ctx, validate=fake_success)
    fake_success.assert_called_once_with()
    assert isinstance(result.exception, ToolArgumentValidationError)
    business.assert_not_awaited()


@pytest.mark.parametrize(('before', 'after'), [
    (None, None), (None, 'new_requirement'), ('old_requirement', 'new_requirement'),
    ('old_requirement', None), ('old_requirement', 'old_requirement'),
])
async def test_save_rechecks_current_wire_after_staging(monkeypatch, before, after):
    from services.adapters.types import StreamChunk
    from services.task_execution import content_delivery, content_objects
    from tests.test_content_objects import model_save_chunk, run_content_loop
    from tests.test_model_directed_loop import case

    runtime, prepared, handler, request = case()
    draft = {'title': '原稿', 'items': [{'title': '标题', 'blocks': [{'title': '要求', 'text': '保留原稿。'}]}]}
    chunk = model_save_chunk(draft)
    stage = content_delivery.stage_response
    staged = []

    async def change_definition(*args, **kwargs):
        parameters = kwargs['wire_parameters']
        assert parameters is prepared.model_offer.functions[content_objects.SAVE]['parameters']
        required = parameters.setdefault('required', [])
        if before:
            required.append(before)
        result = await stage(*args, **kwargs)
        staged.append(bool(result and result[0]))
        if before:
            required.remove(before)
        if after:
            required.append(after)
        return result

    monkeypatch.setattr(content_delivery, 'stage_response', change_definition)

    async def model(**kwargs):
        if not staged:
            yield chunk
        yield StreamChunk(finish_reason='stop')

    await run_content_loop(runtime, prepared, handler, request, model)
    assert staged == [bool(before)]
    assert bool(content_objects.catalog(runtime.task_execution_state)) == (not before and not after)
    result = next(json.loads(m['content']) for m in prepared.messages if m['role'] == 'tool')
    if after:
        assert any(i['path'] == '$.' + after for i in result['issues'])
    elif before:
        assert result['code'] == 'CHAT_PROPOSAL_CHANGED'
