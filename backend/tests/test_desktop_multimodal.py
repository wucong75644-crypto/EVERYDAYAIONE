"""XL-01 HTTP, real DashScope conversion, synthetic media and disposable PostgreSQL."""

import base64
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import shutil
import subprocess

import pytest
from PIL import Image

from services.desktop_catalog import DESKTOP_CHATS
from tests import test_desktop_chat as chat
from tests import test_desktop_ledger as db

system = chat.system
pool = db.pool
subject = db.subject

PATH = chat.PATH
TEXT = {'type': 'text', 'text': '请描述这些素材'}
FAST, MAX, DEEPSEEK, KIMI = DESKTOP_CHATS


def attachment(mime, data):
    kind = mime.split('/')[0] + '_url'
    url = f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')
    return {'type': kind, kind: {'url': url}}


def image(fmt='png', dimensions=(64, 64)):
    out = BytesIO()
    Image.new('RGB', dimensions, color='blue').save(out, fmt)
    return attachment('image/' + fmt, out.getvalue())


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        pytest.skip('requires FFmpeg')
    path = tmp_path_factory.mktemp('desktop') / 'clip.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=64x64',
                    '-t', '2', str(path)], check=True, timeout=10)
    return attachment('video/mp4', path.read_bytes())


def enable(system, model=FAST, vision=True, video=True):
    system.allowed.add(model.model_id)
    configured = replace(model, vision=vision, video_input=video)
    system.catalog._chats[model.alias] = configured


def question(*parts, model=FAST, **params):
    return dict(model=model.alias, messages=[dict(role='user', content=[*parts, TEXT])],
                max_tokens=30000, **params)


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.json()['request_id'] == response.headers['x-request-id']
    assert response.json()['error']['code'] == code
    assert response.headers['cache-control'] == 'no-store'
    assert 'base64,' not in response.text


def blocked(system, body, code, status=400, **kwargs):
    response = system.client.post(PATH, json=body, **kwargs)
    assert_error(response, status, code)
    system.ledger.reserve.assert_not_called()
    assert not system.posted


@pytest.mark.parametrize('model', [FAST, MAX])
@pytest.mark.parametrize('vision,video', [(True, False), (False, True), (True, True), (False, False)])
def test_independent_permissions(system, model, vision, video):
    enable(system, model, vision, video)
    listing = system.client.get('/api/v1/models').json()['data']
    item = next(entry for entry in listing if entry['id'] == model.alias)
    assert item['capabilities'] == dict(type='chat', stream=True, tools=True, vision=vision,
                                        max_chat_request_bytes=8388608, max_inline_media_request_bytes=4194304,
                                        video_input=video, thinking=model is MAX,
                                        max_workspace_images=(2048 if model is MAX else 250) if vision else 0,
                                        max_inline_images=250 if vision else 0,
                                        max_workspace_videos=64 if video else 0, max_inline_videos=64 if video else 0)
    if not vision:
        blocked(system, question(image(), model=model), 'unsupported_capability')
    if not video:
        blocked(system, question(attachment('video/mp4', b''), model=model),
                'unsupported_capability')


def test_default_and_revocation(system):
    entry, = system.client.get('/api/v1/models').json()['data']
    assert not entry['capabilities']['vision'] and not entry['capabilities']['video_input']
    blocked(system, question(image()), 'unsupported_capability')
    enable(system)
    system.allowed.clear()
    assert system.client.get('/api/v1/models').json()['data'] == []
    blocked(system, question(image()), 'model_forbidden', 403)


@pytest.mark.parametrize('model', [DEEPSEEK, KIMI])
def test_other_models_remain_text_only(system, model):
    system.allowed.add(model.model_id)
    entry = system.client.get('/api/v1/models').json()['data'][-1]
    assert entry['capabilities'] == dict(type='chat', stream=True, tools=True, vision=False,
                                         max_chat_request_bytes=8388608, max_inline_media_request_bytes=4194304,
                                         max_workspace_images=0, max_inline_images=0,
                                         max_workspace_videos=0, max_inline_videos=0)
    blocked(system, question(image(), model=model), 'unsupported_capability')


@pytest.mark.parametrize('fmt', ['png', 'webp', 'jpeg'])
def test_image_without_video_permission(system, fmt):
    enable(system, video=False)
    body = question(image(fmt))
    response = system.client.post(PATH, json=body)
    assert response.status_code == 200
    assert system.posted[0]['messages'] == body['messages']


def test_video_without_image_permission(system, clip):
    enable(system, vision=False)
    body = question(clip)
    response = system.client.post(PATH, json=body)
    assert response.status_code == 200
    assert system.posted[0]['messages'] == body['messages']


@pytest.mark.parametrize('model,cost', [(FAST, Decimal('2.057143')), (MAX, Decimal('25.714286'))])
@pytest.mark.parametrize('stream', [True, False])
def test_media_mixture_and_inclusive_usage(system, clip, model, cost, stream):
    enable(system, model)
    body = question(image(), clip, model=model, stream=stream)
    if stream:
        body['stream_options'] = {'include_usage': True}
    body['messages'][:0] = [dict(role='user', content=[TEXT, image('jpeg'), image('webp')]),
                            dict(role='assistant', content='好的')]
    usage = dict(chat.USAGE, prompt_tokens_details=dict(image_tokens=30000, video_tokens=60000))
    system.events = [chat.part(content='蓝色'), chat.part('stop'), {'usage': usage}, '[DONE]']
    r = system.client.post(PATH, json=body)
    assert r.status_code == 200
    if stream:
        assert r.text.endswith('data: [DONE]\n\n')
        first, stop, final = chat.stream_events(r)
        assert first['choices'][0]['delta']['content'] == '蓝色'
        assert stop['choices'][0]['finish_reason'] == 'stop'
        assert final['usage'] == chat.USAGE
    else:
        assert r.json()['choices'][0]['message']['content'] == '蓝色'
        assert r.json()['usage'] == chat.USAGE
    posted, = system.posted
    assert posted['model'] == model.model_id
    assert posted['enable_thinking'] is (model is MAX)
    assert posted['stream_options']['include_usage'] is True
    assert posted['messages'] == body['messages']
    system.ledger.finish.assert_called_once()
    assert system.ledger.finish.call_args.args[1:] == (cost, chat.USAGE)
    assert 'base64,' not in str(system.ledger.mock_calls)


@pytest.mark.parametrize('model', [FAST, MAX])
def test_tools_then_stream_continuation(system, model):
    enable(system, model)
    body = question(image(), image('webp'), model=model, tools=chat.TOOLS)
    call = dict(index=0, id='id1', type='function', function=dict(name='local_status', arguments='{}'))
    system.events = [chat.part(tool_calls=[call]), chat.part('tool_calls'),
                     {'usage': chat.USAGE}, '[DONE]']
    first = system.client.post(PATH, json=body)
    assert first.status_code == 200
    assistant = first.json()['choices'][0]['message']
    assert assistant['tool_calls'][0]['id'] == 'id1'
    body['messages'].extend([assistant, dict(role='tool', tool_call_id='id1', content='完成')])
    system.events = [chat.part('stop', content='已收到'), {'usage': chat.USAGE}, '[DONE]']
    response = system.client.post(PATH, json=dict(body, stream=True), headers={'Idempotency-Key': 'resume'})
    assert '已收到' in response.text and '[DONE]' in response.text
    assert system.posted[1]['messages'][0] == body['messages'][0]
    assert system.posted[1]['messages'][-1] == body['messages'][-1]
    assert system.ledger.finish.call_count == 2
    enable(system, model, vision=False)
    denied = system.client.post(PATH, json=body, headers={'Idempotency-Key': 'revoked'})
    assert_error(denied, 400, 'unsupported_capability')
    assert len(system.posted) == 2 and system.ledger.reserve.call_count == 2


@pytest.mark.parametrize('role', ['system', 'assistant', 'tool'])
def test_media_is_user_only(system, role):
    enable(system)
    body = question(image())
    body['messages'][0]['role'] = role
    blocked(system, body, 'invalid_request')


@pytest.mark.parametrize('segments', [[], [TEXT] * 65, [{'type': 'audio_url'}],
                                      [{'type': 'text', 'text': 'a', 'url': 'extra'}],
                                      [{'type': 'image_url', 'image_url': {'url': 'a', 'token': 'b'}}]])
def test_content_shape(system, segments):
    enable(system)
    body = question()
    body['messages'][0]['content'] = segments
    blocked(system, body, 'invalid_request')


@pytest.mark.parametrize('url', ['https://example.org/a.png', 'file:///example.png',
                                 'data:image/png;base64,@@@', 'data:image/png;base64,YQ==',
                                 'data:video/mp4;base64,dGVzdA==', 'data:image/gif;base64,dGVzdA=='])
def test_invalid_attachment(system, url):
    enable(system)
    blocked(system, question({'type': 'image_url', 'image_url': {'url': url}}), 'invalid_media')


def test_actual_image_and_history_limits(system):
    enable(system)
    spoof = image()
    spoof['image_url']['url'] = spoof['image_url']['url'].replace('image/png', 'image/jpeg')
    blocked(system, question(spoof), 'invalid_media')
    blocked(system, question(image(dimensions=(2001, 2000))), 'invalid_media')
    blocked(system, question(image(dimensions=(8193, 64))), 'invalid_media')
    enable(system, replace(FAST, max_inline_images=None))
    body = question(image())
    body['messages'][:0] = [dict(role='user', content=[image()] * 8), dict(role='assistant', content='ok')]
    blocked(system, body, 'invalid_media')


def test_video_format_and_history_limit(system, clip):
    enable(system)
    blocked(system, question(attachment('video/mp4', b'\x00\x00\x00\x18ftypisom')), 'invalid_media')
    enable(system, replace(FAST, max_inline_videos=-1))
    body = question(clip)
    body['messages'][:0] = [dict(role='user', content=[clip]), dict(role='assistant', content='ok')]
    blocked(system, body, 'invalid_media')


def test_request_limit_measures_actual_bytes(system, monkeypatch):
    from unittest.mock import AsyncMock
    # Isolate the expanded-size slot from the inline media cap being tested.
    monkeypatch.setattr('services.desktop_chat_capacity.acquire', AsyncMock())
    enable(system)
    encoded = json.dumps(question(image()), ensure_ascii=False).encode()
    for length, declared in [(4 << 20, 4 << 20), (len(encoded), len(encoded) - 1)]:
        response = system.client.post(PATH, content=encoded.ljust(length + 1),
                                      headers={'Content-Type': 'application/json',
                                               'Content-Length': str(declared)})
        assert_error(response, 400, 'invalid_request')
    blocked(system, question(attachment('image/png', bytes(3 << 20))), 'invalid_request')
    exact = system.client.post(PATH, content=encoded.ljust(4 << 20),
                               headers={'Content-Type': 'application/json'})
    assert exact.status_code == 200
    system.ledger.reserve.assert_called_once()


def test_pressure_protects_media_without_stopping_text(system, monkeypatch):
    enable(system)
    monkeypatch.setattr('services.desktop_chat_media.low_memory', lambda: True)
    blocked(system, question(image()), 'media_capacity', 503)
    assert system.client.post(PATH, json=chat.QUESTION).status_code == 200


def test_production_switches_require_local_validators(monkeypatch):
    from types import SimpleNamespace
    from core.config import Settings
    from services import desktop_production as prod

    monkeypatch.setattr(prod.features, 'check', lambda fmt: fmt == 'webp')
    monkeypatch.setattr(prod.shutil, 'which', lambda name: '/test/ffprobe' if name == 'ffprobe' else None)
    assert prod._chat_models(SimpleNamespace()) == DESKTOP_CHATS
    defaults = Settings.model_construct()
    fast, deep, *others = prod._chat_models(defaults)
    assert fast.vision and fast.video_input and deep.vision and deep.video_input
    assert others == [DEEPSEEK, KIMI]
    alternate = defaults.model_copy(update={'dashscope_base_url': 'https://invalid.example/v1'})
    assert prod._chat_models(alternate) == DESKTOP_CHATS
    settings = defaults.model_copy(update=dict(dashscope_base_url=defaults.dashscope_base_url + '/',
                                                desktop_qwen_fast_video_input=False,
                                                desktop_qwen_max_vision=False))
    fast, deep, *others = prod._chat_models(settings)
    assert fast.vision and not fast.video_input
    assert not deep.vision and deep.video_input
    assert others == [DEEPSEEK, KIMI]
    monkeypatch.setattr(prod.features, 'check', lambda _: False)
    monkeypatch.setattr(prod.shutil, 'which', lambda _: None)
    assert prod._chat_models(settings) == DESKTOP_CHATS


@pytest.mark.parametrize('denied', [False, True])
def test_real_balance_replay_and_changed_media(system, subject, pool, denied):
    """Translate the fixture's symbolic employee/org names to isolated UUIDs."""
    enable(system)
    ledger, identity = subject
    for action in ('reserve', 'dispatch', 'finish', 'failed', 'uncertain'):
        function = getattr(ledger, action)

        def invoke(actor, *args, method=function):
            assert (actor.user_id, actor.org_id) == ('employee', 'company')
            return method(replace(identity, request_id=actor.request_id), *args)

        getattr(system.ledger, action).side_effect = invoke

    if denied:
        system.status = 400
        system.error_body = {'error': {'code': 'InvalidParameter', 'message': image()['image_url']['url']}}
    body = question(image())
    response = system.client.post(PATH, json=body)
    if denied:
        assert_error(response, 502, 'upstream_error')
    else:
        assert response.status_code == 200
    request_id = response.headers['x-request-id']
    assert db.balance(pool, identity) == (100 if denied else 98)
    receipt = ledger.lookup(identity, PATH, sha256(b'sample').hexdigest())
    assert str(receipt['request_id']) == request_id
    assert receipt['phase'] == ('refunded' if denied else 'confirmed')
    assert receipt['actual'] == (0 if denied else 2)
    for data, code in [(body, 'request_already_completed'), (question(image('jpeg')), 'idempotency_conflict')]:
        replay = system.client.post(PATH, json=data)
        assert_error(replay, 409, code)
        assert replay.headers['x-request-id'] == request_id
    assert len(system.posted) == 1
    assert db.balance(pool, identity) == (100 if denied else 98)


def test_stream_holds_slot_and_releases_after_errors(system, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import anyio

    enable(system)
    entered, release = Event(), Event()
    original = chat.Data.__aiter__

    async def delayed(self):
        entered.set()
        assert await anyio.to_thread.run_sync(release.wait, 10)
        async for chunk in original(self):
            yield chunk

    monkeypatch.setattr(chat.Data, '__aiter__', delayed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(system.client.post, PATH, json=question(image(), stream=True))
        try:
            assert entered.wait(10)
            busy = system.client.post(PATH, json=question(image()), headers={'Idempotency-Key': 'second'})
            assert_error(busy, 503, 'media_capacity')
            large = system.client.post(PATH, content=b' ' * (512 << 10),
                                       headers={'Content-Type': 'application/json'})
            assert_error(large, 503, 'media_capacity')
            system.ledger.reserve.assert_called_once()
        finally:
            release.set()
        assert '[DONE]' in pending.result(timeout=10).text
    malformed = system.client.post(PATH, content=b' ' * (512 << 10),
                                   headers={'Content-Type': 'application/json'})
    assert_error(malformed, 400, 'invalid_request')
    assert system.client.post(PATH, json=question(image()),
                              headers={'Idempotency-Key': 'third'}).status_code == 200


@pytest.mark.parametrize('source,seconds', [('color=blue:s=64x64:r=1', '61'),
                                            ('color=blue:s=3842x64:r=1', '1'),
                                            ('anullsrc', '1')])
def test_mp4_track_limits(system, tmp_path, source, seconds, clip):
    enable(system)
    path = tmp_path / 'reject.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', source, '-t', seconds, str(path)],
                   check=True, timeout=10)
    blocked(system, question(attachment('video/mp4', path.read_bytes())), 'invalid_media')


def test_telemetry_and_error_frames_omit_inline_and_credentials(system):
    from io import StringIO

    from loguru import logger
    from services.agent.observability.model_request import capture_requests

    enable(system)
    rows, logs = [], StringIO()
    sink = logger.add(logs)
    try:
        uri = image()['image_url']['url']
        system.events = [chat.part(content='partial'), {'error': {'message': uri, 'code': 'bad'}}]
        with capture_requests(rows):
            response = system.client.post(PATH, json=question(image(), stream=True))
        assert 'event: error' in response.text and '[DONE]' not in response.text
        assert response.headers['x-request-id'] in response.text
        assert uri not in response.text + logs.getvalue() + str(rows)
        assert 'Bearer sample' not in logs.getvalue() + str(rows)
        system.ledger.uncertain.assert_called_once()
        system.ledger.failed.assert_not_called()
        assert len(system.posted) == 1
    finally:
        logger.remove(sink)


@pytest.mark.parametrize('value,expected', [('0', 0), ('27', 27), ('false', 8), ('-2', 8),
                                           ('1.5', 8), ('9007199254740992', 8), ('3000', 250)])
def test_server_configuration_limits(monkeypatch, value, expected):
    from core.config import Settings
    from services.desktop_production import _chat_models

    monkeypatch.setenv('DESKTOP_QWEN_FAST_MAX_WORKSPACE_IMAGES', value)
    monkeypatch.setenv('DESKTOP_QWEN_MAX_MAX_INLINE_VIDEOS', '1.0')
    monkeypatch.setattr('services.desktop_production.shutil.which', lambda _: '/test/ffprobe')
    fast, deep, *_ = _chat_models(Settings(_env_file=None))
    assert fast.media_limits()['max_workspace_images'] == expected
    assert deep.media_limits()['max_inline_videos'] == 1
