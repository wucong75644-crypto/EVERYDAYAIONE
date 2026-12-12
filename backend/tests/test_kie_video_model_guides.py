"""Every published recipe crosses real MCP parsing/upload/create/wait/show validators.

Only external OSS/KIE I/O and durable DB/cache are substituted. No paid generation.
"""
import importlib.util
from io import BytesIO, StringIO
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from services import kie_video_mcp as service
from services import storage_service
from services.kie_video_model_guides import model_guide
from services.kie_video_models import MODELS
from services.oss_service import OSSService
from tests.test_kie_video_mcp import FakeRedis, FakeStore

spec = importlib.util.spec_from_file_location('guide_bridge', Path(__file__).resolve().parents[2] / 'scripts/kie-mcp-bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

CASES = [(model, example) for model in MODELS for example in model_guide(model)['examples']]
VIDEO_URL = 'https://cdn.everydayai.com.cn/personal/test/guide-result.mp4'


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    store = FakeStore()
    redis_client = AsyncMock(return_value=FakeRedis())
    provider = AsyncMock(return_value={'taskId': 'guide-validation-task'})
    monkeypatch.setattr(service, 'store', store)
    monkeypatch.setattr(service.RedisClient, 'get_client', redis_client)
    monkeypatch.setattr(service, 'get_settings', lambda: SimpleNamespace(kie_mcp_callback_base_url='https://example.com', kie_mcp_token='x' * 40))
    monkeypatch.setattr(service, 'kie_request', provider)
    oss = OSSService.__new__(OSSService)
    oss.cdn_domain = 'cdn.everydayai.com.cn'
    oss.bucket = Mock()
    oss.bucket.put_object.return_value = SimpleNamespace(etag='test-etag')
    getter = Mock(return_value=oss)
    monkeypatch.setattr(storage_service, 'get_oss_service', getter)
    image = BytesIO()
    Image.new('RGB', (16, 16), 'green').save(image, format='PNG')
    path = tmp_path / '用户上传的商品图.png'
    path.write_bytes(image.getvalue())
    return store, redis_client, provider, oss, getter, path


def content(result):
    return json.loads(result[0].text)


@pytest.mark.parametrize('model,example', CASES, ids=[f'{m}:{e["id"]}' for m, e in CASES])
async def test_every_recipe_passes_real_mcp_parameter_validation(isolated, model, example):
    store, _, provider, oss, _, path = isolated
    # Retrieve the same recipe through the actual read-only MCP tool.
    guide = content(await service.mcp.call_tool('get_video_model_guide', {'model': model}))
    recipe = next(item for item in guide['examples'] if item['id'] == example['id'])
    assert recipe == example
    detail = content(await service.mcp.call_tool('get_video_model_example', {'model': model, 'example_id': recipe['id']}))
    assert detail['example'] == recipe
    assert set(recipe['parameter_reasons']) == set(recipe['create_video']['arguments'])
    assert recipe['user_request_example'] and recipe['result_checklist']
    assert recipe['response_examples_are_synthetic']
    receipts = {}
    args = dict(recipe['create_video']['arguments'])
    args = json.loads(json.dumps(args))
    args['request_key'] = 'validated-guide-request'
    for step in recipe['prepare_local_images']:
        outgoing = bridge.prepare_local_upload({'method': 'tools/call', 'id': 1, 'params': {
            'name': step['tool'], 'arguments': {'local_path': str(path)}}})
        uploaded = content(await service.mcp.call_tool(outgoing['params']['name'], outgoing['params']['arguments']))
        step_id = f'upload-{len(receipts)+1}'
        receipts[step_id] = uploaded
        binding = next(b for b in recipe['response_bindings'] if b['from_step'] == step_id)
        assert binding['to_step'] == 'create'
        assert binding['response_field'] == step['use_result']
        assert binding['argument_path'] == step['replace_create_argument']
        field, index = re.fullmatch(r'(\w+)(?:\[(\d+)\])?', binding['argument_path']).groups()
        if index is None:
            args[field] = uploaded[step['use_result']]
        else:
            args[field][int(index)] = uploaded[step['use_result']]
    for step in recipe['prepare_public_media']:
        field, index = re.fullmatch(r'(\w+)\[(\d+)\]', step['parameter']).groups()
        args[field][int(index)] = 'https://media.example.test/source.' + ('mp4' if field == 'reference_video_urls' else 'wav')
    assert 'REPLACE_WITH' not in json.dumps(args)
    estimate_step = next(s for s in recipe['steps'] if s['id'] == 'estimate')
    estimate_args = json.loads(json.dumps(estimate_step['call']['arguments']))
    # Public media uses real test URLs; local-image fields are filled only by declared bindings.
    for field in ('reference_video_urls', 'reference_audio_urls'):
        if field in args:
            estimate_args['input'][field] = args[field]
    for binding in recipe['response_bindings']:
        if binding['to_step'] != 'estimate':
            continue
        prefix, target = binding['argument_path'].split('.', 1)
        assert prefix == 'input'
        field, index = re.fullmatch(r'(\w+)(?:\[(\d+)\])?', target).groups()
        value = receipts[binding['from_step']][binding['response_field']]
        if index is None:
            estimate_args['input'][field] = value
        else:
            estimate_args['input'][field][int(index)] = value
    estimate = content(await service.mcp.call_tool(estimate_step['call']['tool'], estimate_args))
    assert estimate['status'] != 'invalid_input'
    assert estimate_step['response_example'].keys() <= estimate.keys()
    assert estimate_args['input'] == {k: v for k, v in args.items() if k != 'request_key'}
    provider.assert_not_awaited()
    created = content(await service.mcp.call_tool(recipe['create_video']['tool'], args))
    assert created['estimate']['request_fingerprint'] == estimate['request_fingerprint']
    assert created['task_id'] == 'guide-validation-task'
    provider.assert_awaited_once()
    assert provider.call_args.kwargs['json']['model'] == model
    assert oss.bucket.put_object.call_count == len(recipe['prepare_local_images'])
    receipts['create'] = created
    assert next(s for s in recipe['steps'] if s['id'] == 'create')['response_example'].keys() <= created.keys()
    # Real reconciliation consumes a simulated provider result and archive response.
    from services import kie_mcp_task_flow as flow
    row = store.rows[args['request_key']]
    async def finish(target, **changes):
        target.update(changes)
    from unittest.mock import patch
    with patch.object(flow, 'store', SimpleNamespace(finish=finish)):
        await flow.advance(row, request=AsyncMock(return_value={
            'taskId': created['task_id'], 'state': 'success',
            'resultJson': json.dumps({'resultUrls': [VIDEO_URL]})}),
            archiver=AsyncMock(return_value=[VIDEO_URL]))
    for step_id in ('wait', 'show'):
        step = next(s for s in recipe['steps'] if s['id'] == step_id)
        follow = dict(step['call']['arguments'])
        for binding in recipe['response_bindings']:
            if binding['to_step'] == step_id:
                follow[binding['argument_path']] = receipts[binding['from_step']][binding['response_field']]
        result = content(await service.mcp.call_tool(step['call']['tool'], follow))
        receipts[step_id] = result
        assert step['response_example'].keys() <= result.keys()
        assert result['state'] == 'success'
        assert result['video_urls'] == [VIDEO_URL]
        if step_id == 'show':
            assert result['fallback_urls'] == [VIDEO_URL]
    provider.assert_awaited_once()


async def test_guides_are_discoverable_and_readonly_for_every_model(isolated):
    store, redis_client, provider, _, getter, _ = isolated
    catalog = content(await service.mcp.call_tool('list_video_models', {}))
    descriptor = next(t for t in await service.mcp.list_tools() if t.name == 'get_video_model_guide')
    assert descriptor.annotations.readOnlyHint is True
    assert set(descriptor.inputSchema['properties']['model']['enum']) == set(MODELS)
    assert 'get_video_model_guide' in service.mcp.instructions
    assert 'get_video_model_guide' in catalog['guide_workflow']
    for entry in catalog['models']:
        link = entry['guide_tool']
        guide = content(await service.mcp.call_tool(link['name'], link['arguments']))
        assert guide['model'] == entry['model']
        assert guide['capabilities'] == entry
        assert guide['characteristics'] and guide['suitable_scenarios']
        assert guide['parameter_usage']['supported'] and guide['examples']
        assert guide['tutorial']['quick_start'] and guide['tutorial']['how_to_ask']
        for index_entry in guide['example_index']:
            link = index_entry['detail_tool']
            detail = content(await service.mcp.call_tool(link['name'], link['arguments']))
            assert detail['example']['id'] == index_entry['id']
        assert guide['examples_are_templates'] is True
        assert len({item['id'] for item in guide['examples']}) == len(guide['examples'])
    assert len(catalog['models']) == 12
    assert not store.rows
    redis_client.assert_not_awaited()
    provider.assert_not_awaited()
    getter.assert_not_called()


@pytest.mark.parametrize('model', ['bytedance/seedance-2-5', 'pixverse-v6-max/text-to-video', 'unknown/model'])
async def test_removed_or_unknown_models_have_no_guide(isolated, model):
    with pytest.raises(ToolError):
        await service.mcp.call_tool('get_video_model_guide', {'model': model})
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


def test_kling_flash_guides_do_not_advertise_last_or_middle_frames():
    flash = model_guide('kling-4.0/flash-keyframe-to-video')
    assert '不支持尾帧、中间关键帧' in flash['parameter_usage']['media_and_modes']
    assert {'end_image_url', 'keyframe_urls', 'reference_image_urls', 'dynamic_range'} <= set(flash['parameter_usage']['unsupported'])
    for example in flash['examples']:
        assert not {'end_image_url', 'keyframe_urls', 'dynamic_range'} & example['create_video']['arguments'].keys()
    standard = model_guide('kling-4.0/keyframe-to-video')
    assert {'end_image_url', 'keyframe_urls', 'dynamic_range'} <= set(standard['parameter_usage']['supported'])
    for model in ('kling-4.0/reference-to-video', 'kling-4.0/flash-reference-to-video'):
        guide = model_guide(model)
        assert '不接受image_url' in guide['parameter_usage']['media_and_modes']
        assert {'image_url', 'end_image_url', 'keyframe_urls'} <= set(guide['parameter_usage']['unsupported'])


def test_examples_are_templates_with_explicit_media_audio_and_billing_boundaries():
    for model, example in CASES:
        guide = model_guide(model)
        assert guide['example_replacement_rules']
        assert '不代表' in guide['validation_scope']
        args = example['create_video']['arguments']
        assert args['request_key'] == 'REPLACE_WITH_NEW_REQUEST_KEY'
        assert example['follow_up'][0]['arguments']['task_id'] == '$CREATE_RESULT_TASK_ID'
        assert 'on_fail' in example['follow_up'][0]
        if args['sound']:
            assert any('用户需要/接受声音' in note for note in example['preconditions'])
        if args.get('reference_video_urls'):
            assert any('输入时长也计费' in note for note in example['preconditions'])
        if args.get('reference_task_type') == 'edit':
            assert args['duration_seconds'] == -1
            assert any('实际输出时长计费' in note and '不能' in note for note in example['preconditions'])
        assert not any('upload_local_image' == step.get('tool') for step in example['prepare_public_media'])


def test_stdio_http_client_receives_all_twelve_guides_without_losing_examples(monkeypatch, isolated, tmp_path):
    test_mcp = service.PlayerMCP('Guide protocol test', stateless_http=True,
                                 json_response=True, streamable_http_path='/', instructions=service.mcp.instructions)
    for function in (service.list_video_models, service.get_video_model_guide, service.get_video_model_example, service.recommend_video_model, service.estimate_video_cost):
        test_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))(function)

    @asynccontextmanager
    async def lifespan(app):
        async with test_mcp.session_manager.run():
            yield

    app = Starlette(routes=[Mount('/api/kie-mcp', service.BearerAuth(test_mcp.streamable_http_app()))], lifespan=lifespan)
    token = tmp_path / 'token'
    token.write_text('x' * 40)
    token.chmod(0o600)
    output = StringIO()
    messages = [
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'guide-client', 'version': '1'}}},
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'list_video_models', 'arguments': {}}},
    ]
    messages += [{'jsonrpc': '2.0', 'id': index + 4, 'method': 'tools/call',
                 'params': {'name': 'get_video_model_guide', 'arguments': {'model': model}}}
                 for index, model in enumerate(MODELS)]
    messages += [{'jsonrpc': '2.0', 'id': index + 100, 'method': 'tools/call',
                  'params': {'name': 'get_video_model_example', 'arguments': {'model': model, 'example_id': e['id']}}}
                 for index, (model, e) in enumerate(CASES)]
    messages += [{'jsonrpc': '2.0', 'id': index + 1000, 'method': 'tools/call',
                  'params': {'name': 'get_video_model_guide', 'arguments': {'model': model, 'include_examples': False}}}
                 for index, model in enumerate(MODELS)]
    messages += [{'jsonrpc': '2.0', 'id': index + 2000, 'method': 'tools/call',
                  'params': {'name': 'recommend_video_model', 'arguments': e['recommend_video_model']['arguments']}}
                 for index, (_, e) in enumerate(CASES)]
    messages += [{'jsonrpc': '2.0', 'id': index + 3000, 'method': 'tools/call',
                  'params': {'name': 'estimate_video_cost', 'arguments': e['estimate_video_cost']['arguments']}}
                 for index, (_, e) in enumerate(CASES)]
    with TestClient(app) as client:
        def open_request(request, timeout):
            response = client.post('/api/kie-mcp/', content=request.data, headers=dict(request.header_items()))
            assert response.status_code in (200, 202)
            wrapper = Mock()
            wrapper.__enter__ = Mock(return_value=wrapper)
            wrapper.__exit__ = Mock(return_value=None)
            wrapper.read.return_value = response.content
            return wrapper

        opener = Mock()
        opener.open.side_effect = open_request
        monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
        monkeypatch.setattr(bridge.sys, 'argv', ['bridge', 'https://example.com/api/kie-mcp/', str(token)])
        monkeypatch.setattr(bridge.sys, 'stdin', StringIO(''.join(json.dumps(message) + '\n' for message in messages)))
        monkeypatch.setattr(bridge.sys, 'stdout', output)
        bridge.main()
    received = {item['id']: item for item in map(json.loads, output.getvalue().splitlines())}
    assert all('error' not in item and not item['result'].get('isError') for item in received.values())
    descriptor = next(tool for tool in received[2]['result']['tools'] if tool['name'] == 'get_video_model_guide')
    assert descriptor['annotations']['readOnlyHint'] is True
    assert len(json.loads(received[3]['result']['content'][0]['text'])['models']) == 12
    for index, model in enumerate(MODELS):
        assert json.loads(received[index + 4]['result']['content'][0]['text']) == model_guide(model)
    for index, model in enumerate(MODELS):
        concise = json.loads(received[index + 1000]['result']['content'][0]['text'])
        expected = model_guide(model)
        expected.pop('examples')
        assert concise == expected
    descriptors = {tool['name']: tool for tool in received[2]['result']['tools']}
    assert all(descriptors[name]['annotations']['readOnlyHint'] for name in ('recommend_video_model', 'estimate_video_cost'))
    for index, (model, e) in enumerate(CASES):
        recommendation = json.loads(received[index + 2000]['result']['content'][0]['text'])
        assert recommendation['decision_status'] == 'selected' and recommendation['model'] == model
        estimate = json.loads(received[index + 3000]['result']['content'][0]['text'])
        assert estimate['status'] in ('complete', 'partial', 'unavailable')
        if e['create_video']['arguments'].get('reference_video_urls'):
            assert estimate['estimated_credits'] is None
        detail = json.loads(received[index + 100]['result']['content'][0]['text'])
        assert detail['example'] == e
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('fault', ['upload-failed', 'invalid-arguments', 'submission-unknown',
                                  'wait-timeout', 'query-error', 'generation-failed', 'generation-retry-scheduled',
                                  'archive-pending', 'client-disconnected', 'no-inline-player'])
async def test_tutorial_recovery_branches_use_real_tools_without_second_submission(isolated, monkeypatch, model, fault):
    store, _, provider, oss, _, path = isolated
    guide = content(await service.mcp.call_tool('get_video_model_guide', {'model': model}))
    recipe = guide['examples'][0]
    branch = next(b for b in recipe['recovery'] if b['id'] == fault)
    args = dict(recipe['create_video']['arguments'], request_key='recovery-guide-request')
    if 'image_url' in args:
        args['image_url'] = 'https://media.example.test/first.png'
    if fault == 'upload-failed':
        oss.bucket.put_object.side_effect = RuntimeError('simulated OSS outage')
        outgoing = bridge.prepare_local_upload({'method': 'tools/call', 'id': 1, 'params': {
            'name': 'upload_local_image', 'arguments': {'local_path': str(path)}}})
        with pytest.raises(ToolError):
            await service.mcp.call_tool(outgoing['params']['name'], outgoing['params']['arguments'])
        assert branch['action'] == 'stop_before_create'
        assert not store.rows
        provider.assert_not_awaited()
        return
    if fault == 'invalid-arguments':
        args['duration_seconds'] = 999
        with pytest.raises(ToolError):
            await service.mcp.call_tool('create_video', args)
        assert branch['action'] == 'fix_before_create'
        assert not store.rows
        provider.assert_not_awaited()
        return
    if fault == 'submission-unknown':
        provider.side_effect = TimeoutError('create receipt lost')
    created = content(await service.mcp.call_tool('create_video', args))
    task_id = created['task_id']
    row = store.rows[args['request_key']]
    # Expire bounded waits without spending real 40-second intervals.
    monkeypatch.setattr(service.asyncio, 'sleep', AsyncMock(side_effect=TimeoutError()))
    if fault == 'submission-unknown':
        assert created['state'] == 'submission_unknown'
        assert task_id == created['local_task_id']
        result = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id, 'wait_seconds': 40}))
        assert result['continue_waiting'] and result['wait_timed_out']
        reused = content(await service.mcp.call_tool('create_video', args))
        assert reused['reused'] and reused['task_id'] == task_id
        from services import kie_mcp_task_flow as flow
        async def finish(target, **changes):
            target.update(changes)
            return target
        monkeypatch.setattr(flow, 'store', SimpleNamespace(finish=finish))
        row['callback_candidate'] = 'recovered-provider-task'
        # Reconcile only after provider metadata matches this reserved request.
        await flow.advance(row, request=AsyncMock(return_value={
            'taskId': 'recovered-provider-task', 'model': model, 'state': 'success',
            'param': json.dumps(row['payload']), 'resultJson': json.dumps({'resultUrls': [VIDEO_URL]})}),
            archiver=AsyncMock(return_value=[VIDEO_URL]))
        resumed = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))
        assert resumed['state'] == 'success' and resumed['task_id'] == 'recovered-provider-task'
        shown = content(await service.mcp.call_tool('show_video', {'task_id': resumed['task_id']}))
        assert shown['fallback_urls'] == [VIDEO_URL]
        assert branch['action'] == 'wait_same_task'
    elif fault == 'wait-timeout':
        result = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id, 'wait_seconds': 40}))
        assert result['wait_timed_out'] and result['continue_waiting'] and not result['failed']
        row.update(state='success', storage_state='stored', archived_urls=[VIDEO_URL])
        resumed = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))
        assert resumed['state'] == 'success' and not resumed['continue_waiting']
        assert branch['action'] == 'wait_same_task'
    elif fault == 'query-error':
        original = store.get
        monkeypatch.setattr(store, 'get', AsyncMock(side_effect=RuntimeError('DB unavailable')))
        result = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))
        assert result['query_error'] == 'TASK_QUERY_UNAVAILABLE' and result['continue_waiting']
        monkeypatch.setattr(store, 'get', original)
        row.update(state='success', storage_state='stored', archived_urls=[VIDEO_URL])
        assert content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))['state'] == 'success'
        assert branch['action'] == 'retry_query_only'
    elif fault == 'generation-failed':
        from services import kie_mcp_task_flow as flow
        async def finish(target, **changes):
            target.update(changes)
            return target
        monkeypatch.setattr(flow, 'store', SimpleNamespace(finish=finish))
        await flow.advance(row, request=AsyncMock(return_value={'taskId': task_id, 'state': 'fail'}))
        result = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))
        assert result['failed'] and not result['continue_waiting']
        assert result['error_code'] == 'PROVIDER_GENERATION_FAILED'
        assert branch['action'] == 'stop'
    elif fault == 'generation-retry-scheduled':
        from datetime import datetime, timedelta, timezone
        from services import kie_mcp_task_flow as flow
        async def finish(target, **changes):
            delay = changes.pop('delay_seconds', 10)
            target.update(changes, next_check_at=datetime.now(timezone.utc)+timedelta(seconds=delay))
            return target
        monkeypatch.setattr(flow, 'store', SimpleNamespace(finish=finish))
        await flow.advance(row, request=AsyncMock(return_value={'taskId': task_id, 'state': 'fail',
                           'failCode': '500', 'failMsg': 'InternalError', 'creditsConsumed': 0}))
        result = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id, 'wait_seconds': 40}))
        # Models with unknown/conditional price cannot schedule even a zero-charge retry.
        if result['state']=='retry_wait':
            assert result['continue_waiting'] and not result['failed']
            assert result['recovery']['status']=='retry_scheduled' and result['recovery']['next_retry_at']
            assert result['recovery']['total_credits']==0 and result['recovery']['max_attempts']==3
        else:
            assert result['state']=='fail' and result['recovery']['stop_reason']=='retry_price_unknown'
        assert result['failure']['provider_message']=='InternalError'
        assert result['recovery']['automatic_model_switch'] is False
        reused = content(await service.mcp.call_tool('create_video', args))
        assert reused['reused'] and reused['state']==result['state']
        assert branch['action']=='wait_same_task'
    elif fault == 'archive-pending':
        from services import kie_mcp_task_flow as flow
        async def finish(target, **changes):
            target.update(changes)
            return target
        monkeypatch.setattr(flow, 'store', SimpleNamespace(finish=finish))
        request = AsyncMock(return_value={'taskId': task_id, 'state': 'success',
                                          'resultJson': json.dumps({'resultUrls': [VIDEO_URL]})})
        await flow.advance(row, request=request, archiver=AsyncMock(side_effect=RuntimeError('OSS outage')))
        waiting = content(await service.mcp.call_tool('wait_video_task', {'task_id': task_id}))
        assert waiting['state'] == 'success' and waiting['storage_state'] == 'retry' and waiting['warning']
        shown = content(await service.mcp.call_tool('show_video', {'task_id': task_id}))
        assert shown['fallback_urls'] == [VIDEO_URL]
        await flow.advance(row, request=request, archiver=AsyncMock(return_value=[VIDEO_URL]))
        shown = content(await service.mcp.call_tool('show_video', {'task_id': task_id}))
        assert shown['storage_state'] == 'stored'
        request.assert_awaited_once()
        assert branch['action'] == 'deliver_and_finish'
        assert '立即交付' in branch['instruction']
    elif fault == 'client-disconnected':
        listing = content(await service.mcp.call_tool(branch['tool'], branch['arguments']))
        recovered = next(t for t in listing['tasks'] if t['request_key'] == args['request_key'])
        assert recovered['model'] == model and recovered['task_id'] == task_id
        resumed = content(await service.mcp.call_tool('wait_video_task', {'task_id': recovered['task_id']}))
        assert resumed['task_id'] == task_id and resumed['continue_waiting']
        assert branch['action'] == 'list_and_resume'
    else:
        row.update(state='success', storage_state='stored', archived_urls=[VIDEO_URL])
        result = content(await service.mcp.call_tool('show_video', {'task_id': task_id}))
        assert result['fallback_urls'] == [VIDEO_URL] and result['display_guidance']
        assert branch['action'] == 'show_link'
    provider.assert_awaited_once()


async def test_unknown_example_is_readonly_and_has_discovery_hint(isolated):
    with pytest.raises(ToolError, match='example_index'):
        await service.mcp.call_tool('get_video_model_example', {'model': MODELS[0], 'example_id': 'not-a-case'})
    descriptor = next(t for t in await service.mcp.list_tools() if t.name == 'get_video_model_example')
    assert descriptor.annotations.readOnlyHint
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


@pytest.mark.parametrize('model', MODELS)
async def test_concise_guide_keeps_tutorial_and_all_detail_links(isolated, model):
    full = content(await service.mcp.call_tool('get_video_model_guide', {'model': model}))
    concise = content(await service.mcp.call_tool('get_video_model_guide', {'model': model, 'include_examples': False}))
    assert 'examples' not in concise
    assert concise['tutorial'] == full['tutorial']
    assert len(json.dumps(concise)) < len(json.dumps(full))
    assert concise['example_index'] == full['example_index']
    for entry in concise['example_index']:
        tool = entry['detail_tool']
        fetched = content(await service.mcp.call_tool(tool['name'], tool['arguments']))
        assert fetched['example'] == next(e for e in full['examples'] if e['id'] == entry['id'])
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


@pytest.mark.parametrize('model', ['bytedance/seedance-2-5', 'pixverse-v6-max/text-to-video', 'unknown/model'])
async def test_detail_does_not_fallback_for_removed_models(isolated, model):
    with pytest.raises(ToolError):
        await service.mcp.call_tool('get_video_model_example', {'model': model, 'example_id': 'text'})
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()
