"""Actual routing transport boundary: bad wire input must reach one precise repair."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from services.agent.image.ecommerce_planner import workflow
from services.task_execution.image_reference_catalog import ImageReferences
from tests.test_image_reference_catalog import snapshot


def response(arguments):
    return {'choices': [{'message': {'tool_calls': [{'function': {
        'name': 'select_image_workflow', 'arguments': arguments if isinstance(arguments, str) else json.dumps(arguments)}}]}}]}


def setup(monkeypatch):
    source = snapshot(); source['catalog_version'] = 2
    refs = ImageReferences(source)
    good = {'kind': 'ordinary_image', 'mode': 'new', 'reuse_through_stage': 0, 'intent': 'write', 'image_count': 3,
        'request_context': {'size': {}, 'platform': None, 'media': None, 'deliveries': [],
            'materials': [{'reference': {'image_ref': next(iter(refs.references))}, 'role': '保持本子外形', 'usage': 'input'}],
            'image_action': None, 'image_completion_scope': None,
            'target': {'kind': 'current', 'basis': 'current_input'}, 'focus': 'current_request'}}
    router = SimpleNamespace(close=AsyncMock(), call_tool_model=AsyncMock())
    monkeypatch.setattr('services.intent_router.IntentRouter', lambda: router)
    monkeypatch.setattr('core.config.get_settings', lambda: SimpleNamespace(intent_router_enabled=True,
        dashscope_api_key='offline', intent_router_model='offline', intent_router_timeout=5))
    return router, refs, {'request_resolution': source}, good


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['outer_scope', 'outer_materials', 'nested_string', 'missing', 'bad_json', 'duplicate', 'no_call'])
async def test_real_failure_shapes_get_specific_one_attempt_repair(monkeypatch, fault):
    router, refs, context, good = setup(monkeypatch)
    bad = copy.deepcopy(good)
    bad['image_count'] = '3'  # Both actual captures contained this accepted compatibility form.
    if fault == 'outer_scope':
        bad['request_context']['image_completion_scope'] = {'after_images': 'terminal', 'evidence': ['先看方案，不出图。']}
        bad['image_completion_scope'] = json.dumps(bad['request_context']['image_completion_scope'])
    elif fault == 'outer_materials': bad['materials'] = json.dumps(bad['request_context']['materials'])
    elif fault == 'nested_string': bad['request_context']['materials'] = json.dumps(bad['request_context']['materials'])
    elif fault == 'missing': bad.pop('intent')
    elif fault == 'bad_json': bad = '{"intent":"write"'
    elif fault == 'duplicate': bad = '{"intent":"write","intent":"generate"}'
    bad_response = {'choices': [{'message': {'content': '好的'}}]} if fault == 'no_call' else response(bad)
    router.call_tool_model.side_effect = [bad_response, response(good)]
    text = '帮我想三个蓝白灯塔封面方案，本子的样子别改。先看方案，不出图。'
    result = await workflow.classify_current_window(text, context=context, image_references=refs)
    assert result['intent'] == 'write' and result['image_count'] == 3
    assert result['request_context']['target'] == workflow.Target.model_validate(good['request_context']['target']).model_dump(mode='json',exclude_none=True)
    assert router.call_tool_model.await_count == 2
    first, second = [call.kwargs for call in router.call_tool_model.await_args_list]
    correction = json.loads(second['text'])['available_context']['routing_parameter_correction']
    assert correction['code'] == 'IMAGE_WORKFLOW_ARGUMENTS_INVALID' and correction['issues']
    assert json.loads(first['text'])['raw_user_input'] == json.loads(second['text'])['raw_user_input'] == text
    assert first['tools'] == second['tools']
    assert 'routing_parameter_correction' not in context
    if fault in {'outer_scope', 'outer_materials'}:
        field = 'image_completion_scope' if fault == 'outer_scope' else 'materials'
        assert correction['issues'][0]['path'] == '$.' + field
        assert 'request_context.' + field in correction['issues'][0]['reason']
    for tool in second['tools']:
        schema = tool['function']['parameters']
        for example in schema['examples']:
            Draft202012Validator(schema).validate(example)
        assert json.dumps(schema['examples'], ensure_ascii=False) in second['system_prompt']


@pytest.mark.asyncio
async def test_second_failure_stops_and_transport_failure_does_not_format_retry(monkeypatch):
    router, refs, context, good = setup(monkeypatch)
    bad = {**good, 'materials': '[]'}
    router.call_tool_model.return_value = response(bad)
    result = await workflow.classify_current_window('先看三个方案', context=context, image_references=refs)
    assert result['rejection']['code'] == 'IMAGE_WORKFLOW_ARGUMENTS_INVALID'
    assert router.call_tool_model.await_count == 2
    router.call_tool_model.reset_mock(side_effect=True)
    router.call_tool_model.side_effect = TimeoutError('offline test')
    assert await workflow.classify_current_window('先看三个方案', context=context, image_references=refs) == {'kind': 'unavailable'}
    assert router.call_tool_model.await_count == 1


@pytest.mark.asyncio
async def test_known_defaults_and_advisory_scope_keep_existing_semantics(monkeypatch):
    router, refs, context, good = setup(monkeypatch)
    good['image_count'] = '3'
    good['request_context'].update(size=None, media=None, image_completion_scope='{"after_images":"terminal"}')
    router.call_tool_model.return_value = response(good)
    result = await workflow.classify_current_window('写三个方案', context=context, image_references=refs)
    assert router.call_tool_model.await_count == 1
    assert result['image_count'] == 3 and result['intent'] == 'write'
    assert result['request_context']['size'] == {}
    assert result['request_context']['media']['approved'] == []
    assert result['request_context']['image_completion_scope']['after_images'] == 'unknown'


@pytest.mark.asyncio
async def test_full_examples_cover_history_edit_and_continuation_without_changing_selection(monkeypatch):
    router, refs, context, good = setup(monkeypatch)
    source = context['request_resolution']['input_message_id']
    context['saved_groups'] = [{'artifact_id': 'old-plan', 'revision': 2,
        'source_request': {'message_id': source}, 'items': [{'item_index': 3, 'title': '旧稿'}]}]
    router.call_tool_model.return_value = response(good)
    result = await workflow.classify_current_window('写三个方案', context=context, image_references=refs)
    sent = router.call_tool_model.await_args.kwargs
    schema = sent['tools'][0]['function']['parameters']
    examples = schema['examples']
    assert {e['intent'] for e in examples} >= {'write', 'execute_saved', 'edit', 'write_then_submit_images'}
    for example in examples:
        Draft202012Validator(schema).validate(example)
    assert result['intent'] == 'write' and result['request_context']['target']['kind'] == 'current'
    assert any(e['request_context']['image_completion_scope'] and
        e['request_context']['image_completion_scope']['after_images'] == 'continue' for e in examples)
