"""Contracts independently checked against the six official input schemas on 2026-12-11."""
from types import SimpleNamespace
import json
from unittest.mock import AsyncMock

import pytest

from services import kie_video_mcp as service
from tests.test_kie_video_mcp import FakeRedis, FakeStore

IMAGE = 'https://cdn.example.com/product.jpg'
END = 'https://cdn.example.com/end.jpg'
MID = 'https://cdn.example.com/middle.jpg'
VIDEO = 'https://cdn.example.com/reference.mp4'
NATIVE = ['kling-4.0/reference-to-video', 'kling-4.0/keyframe-to-video',
          'kling-4.0/flash-reference-to-video', 'kling-4.0/flash-keyframe-to-video']
HAPPY = ['happywan/video', 'happywan/video-prime']


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    redis = FakeRedis()
    store = FakeStore()
    provider = AsyncMock(return_value={'taskId': 'new-generation-task'})
    redis_client = AsyncMock(return_value=redis)
    monkeypatch.setattr(service, 'get_settings', lambda: SimpleNamespace(kie_mcp_callback_base_url='https://example.com'))
    monkeypatch.setattr(service, 'store', store)
    monkeypatch.setattr(service.RedisClient, 'get_client', redis_client)
    monkeypatch.setattr(service, 'kie_request', provider)
    return provider, redis_client, store


@pytest.mark.parametrize('model,options,expected', [
    ('kling-4.0/reference-to-video', {'sound': True, 'reference_image_urls': [IMAGE], 'reference_video_urls': [VIDEO]},
     {'duration': 5, 'resolution': '720p', 'dynamic_range': 'sdr', 'aspect_ratio': '16:9',
      'image_urls': [IMAGE], 'video_urls': [VIDEO], 'keep_original_sound': False}),
    ('kling-4.0/keyframe-to-video', {'sound': True, 'image_url': IMAGE, 'end_image_url': END,
                                  'keyframe_urls': [MID], 'resolution': '1080p', 'dynamic_range': 'hdr', 'duration_seconds': 30},
     {'duration': 30, 'resolution': '1080p', 'dynamic_range': 'hdr', 'aspect_ratio': '16:9',
      'first_frame_url': IMAGE, 'last_frame_url': END, 'keyframe_urls': [MID]}),
    ('kling-4.0/flash-reference-to-video', {'sound': True, 'reference_image_urls': [IMAGE], 'duration_seconds': 20},
     {'duration': 20, 'resolution': '720p', 'aspect_ratio': '16:9', 'image_urls': [IMAGE]}),
    ('kling-4.0/flash-keyframe-to-video', {'sound': True, 'image_url': IMAGE},
     {'duration': 5, 'resolution': '720p', 'first_frame_url': IMAGE}),
    ('happywan/video', {'image_url': IMAGE, 'end_image_url': END, 'duration_seconds': 45},
     {'duration': 45, 'resolution': '1080P', 'aspect_ratio': '16:9', 'audio': False,
      'first_frame_url': IMAGE, 'last_frame_url': END, 'output_format': 'mp4', 'reference_task_type': 'auto'}),
    ('happywan/video-prime', {'reference_image_urls': [IMAGE] * 50, 'reference_video_urls': [VIDEO] * 10,
                            'reference_audio_urls': ['https://cdn.example.com/voice.wav'] * 10, 'sound': True},
     {'duration': 5, 'resolution': '1080P', 'aspect_ratio': '16:9', 'audio': True, 'output_format': 'mp4',
      'reference_task_type': 'reference', 'reference_image_urls': [IMAGE] * 50,
      'reference_video_urls': [VIDEO] * 10, 'reference_audio_urls': ['https://cdn.example.com/voice.wav'] * 10}),
])
async def test_exact_provider_payload_and_saved_callback(isolated, model, options, expected):
    provider, _, store = isolated
    result = await service.create_video('new-contract-request', 'A product rotates gently', model=model, **options)
    sent = provider.call_args.kwargs['json']
    assert sent['model'] == model
    assert sent['input'] == {'prompt': 'A product rotates gently', **expected}
    assert sent == store.rows['new-contract-request']['payload']
    assert sent['callBackUrl'].endswith(result['local_task_id'])
    provider.assert_awaited_once()


@pytest.mark.parametrize('model', NATIVE)
async def test_native_audio_needs_explicit_opt_in_before_any_reservation(isolated, model):
    provider, redis_client, store = isolated
    with pytest.raises(ValueError, match='cannot disable native audio'):
        await service.create_video('silent-must-not-spend', 'A silent product video', model=model)
    provider.assert_not_awaited()
    redis_client.assert_not_awaited()
    assert not store.rows


@pytest.mark.parametrize('model', HAPPY)
async def test_happywan_overrides_provider_audio_default_and_supports_last_frame(isolated, model):
    provider, _, _ = isolated
    await service.create_video('happy-default-silent', 'Move towards the supplied last frame', model=model, end_image_url=END)
    sent = provider.call_args.kwargs['json']['input']
    assert sent['audio'] is False
    assert sent['last_frame_url'] == END
    assert 'first_frame_url' not in sent


@pytest.mark.parametrize('model', HAPPY)
@pytest.mark.parametrize('mode,duration', [('edit', -1), ('extend', 8)])
async def test_happywan_edit_and_extend_are_explicit(isolated, model, mode, duration):
    provider, _, _ = isolated
    await service.create_video('happy-explicit-edit', 'Replace the sky in Video1', model=model,
                               reference_task_type=mode, reference_video_urls=[VIDEO],
                               duration_seconds=duration, aspect_ratio='adaptive')
    sent = provider.call_args.kwargs['json']['input']
    assert sent['reference_task_type'] == mode
    assert sent['duration'] == duration
    assert sent['output_format'] == 'mp4'
    assert sent['audio'] is False


@pytest.mark.parametrize('model,options', [
    ('kling-4.0/keyframe-to-video', {'duration_seconds': 31}),
    ('kling-4.0/keyframe-to-video', {'dynamic_range': 'hdr'}),
    ('kling-4.0/keyframe-to-video', {'keyframe_urls': [MID] * 9}),
    ('kling-4.0/keyframe-to-video', {'keyframe_urls': ['file:///private/image.jpg']}),
    ('kling-4.0/reference-to-video', {'image_url': IMAGE}),
    ('kling-4.0/reference-to-video', {'reference_image_urls': [IMAGE] * 11}),
    ('kling-4.0/reference-to-video', {'reference_audio_urls': ['https://cdn.example.com/audio.wav']}),
    ('kling-4.0/flash-keyframe-to-video', {'end_image_url': END, 'image_url': IMAGE}),
    ('kling-4.0/flash-keyframe-to-video', {'keyframe_urls': [MID]}),
    ('kling-4.0/flash-reference-to-video', {'duration_seconds': 21}),
    ('kling-4.0/flash-reference-to-video', {'resolution': '1080p'}),
    ('kling-4.0/flash-reference-to-video', {'dynamic_range': 'sdr'}),
    ('happywan/video', {'duration_seconds': 46}),
    ('happywan/video', {'duration_seconds': -1}),
    ('happywan/video', {'resolution': '4k'}),
    ('happywan/video', {'reference_image_urls': [IMAGE] * 51}),
    ('happywan/video-prime', {'reference_video_urls': [VIDEO] * 11}),
    ('happywan/video-prime', {'reference_audio_urls': ['https://cdn.example.com/audio.wav'] * 11}),
    ('happywan/video', {'image_url': IMAGE, 'reference_image_urls': [IMAGE]}),
    ('happywan/video', {'reference_task_type': 'edit', 'aspect_ratio': 'adaptive', 'duration_seconds': -1}),
    ('happywan/video', {'reference_task_type': 'edit', 'reference_video_urls': [VIDEO], 'aspect_ratio': 'adaptive'}),
    ('happywan/video', {'reference_task_type': 'extend', 'reference_video_urls': [VIDEO]}),
    ('happywan/video', {'reference_task_type': 'auto'}),
    ('kling-3.0/video', {'keyframe_urls': [MID]}),
    ('kling-3.0/video', {'dynamic_range': 'hdr', 'resolution': '1080p'}),
    ('wan/3-0-video', {'reference_task_type': 'extend', 'reference_video_urls': [VIDEO], 'aspect_ratio': 'adaptive'}),
])
async def test_invalid_options_never_reserve_or_spend(isolated, model, options):
    provider, redis_client, store = isolated
    with pytest.raises(ValueError):
        await service.create_video('invalid-new-options', 'A product rotates', model=model, sound=True, **options)
    provider.assert_not_awaited()
    redis_client.assert_not_awaited()
    assert not store.rows


async def test_new_options_participate_in_deduplication(isolated):
    provider, _, _ = isolated
    args = dict(model='kling-4.0/keyframe-to-video', sound=True, image_url=IMAGE,
                keyframe_urls=[MID], resolution='1080p', dynamic_range='hdr')
    await service.create_video('same-hdr-request', 'A product rotates', **args)
    assert (await service.create_video('same-hdr-request', 'A product rotates', **args))['reused']
    with pytest.raises(ValueError, match='different request'):
        await service.create_video('same-hdr-request', 'A product rotates', **{**args, 'dynamic_range': 'sdr'})
    provider.assert_awaited_once()


@pytest.mark.parametrize('model,prompt,options', [
    ('kling-4.0/reference-to-video', '@image_2 rotates', {'reference_image_urls': [IMAGE]}),
    ('kling-4.0/keyframe-to-video', '@last_frame is the end', {'image_url': IMAGE}),
    ('kling-4.0/keyframe-to-video', '@keyframe_2 appears', {'image_url': IMAGE, 'keyframe_urls': [MID]}),
])
async def test_undeclared_kling_mentions_fail_before_spending(isolated, model, prompt, options):
    provider, redis_client, _ = isolated
    with pytest.raises(ValueError, match='undeclared'):
        await service.create_video('undeclared-frame', prompt, model=model, sound=True, **options)
    provider.assert_not_awaited()
    redis_client.assert_not_awaited()


@pytest.mark.parametrize('model,prompt,options', [
    ('kling-4.0/reference-to-video', '@image_1中的商品使用@video_1的镜头',
     {'reference_image_urls': [IMAGE], 'reference_video_urls': [VIDEO]}),
    ('kling-4.0/keyframe-to-video', '@first_frame -> @keyframe_1 -> @last_frame',
     {'image_url': IMAGE, 'keyframe_urls': [MID], 'end_image_url': END}),
    ('kling-4.0/flash-keyframe-to-video', '@first_frame中的商品缓慢旋转', {'image_url': IMAGE}),
])
async def test_declared_kling_mentions_are_accepted(isolated, model, prompt, options):
    await service.create_video('declared-frame-request', prompt, model=model, sound=True, **options)
    isolated[0].assert_awaited_once()


async def test_catalog_truthfully_distinguishes_native_audio_and_optional_audio():
    models = {item['model']: item for item in (await service.list_video_models())['models']}
    assert len(models) == 12
    for model in NATIVE:
        assert models[model]['audio'] == 'native_requires_opt_in'
        assert models[model]['audio_default'] is None
        assert 'sound=true' in models[model]['audio_guidance']
    for model in HAPPY:
        assert models[model]['audio_default'] is False
        assert models[model]['reference_images'] == 50
    schema = next(tool for tool in await service.mcp.list_tools() if tool.name == 'create_video').inputSchema
    assert set(schema['properties']['model']['enum']) == set(models)
    assert schema['properties']['sound']['default'] is False


@pytest.mark.parametrize('model,options', [
    ('kling-4.0/keyframe-to-video', {'sound': True, 'image_url': IMAGE, 'keyframe_urls': [MID],
                                  'dynamic_range': 'hdr', 'resolution': '1080p'}),
    ('happywan/video', {'reference_task_type': 'edit', 'reference_video_urls': [VIDEO],
                       'duration_seconds': -1, 'aspect_ratio': 'adaptive'}),
])
async def test_mcp_typed_tool_accepts_new_option_fields(isolated, model, options):
    result = await service.mcp.call_tool('create_video', {
        'request_key': 'typed-new-options', 'prompt': 'A product demonstration', 'model': model, **options,
    })
    assert json.loads(result[0].text)['task_id'] == 'new-generation-task'
    isolated[0].assert_awaited_once()
