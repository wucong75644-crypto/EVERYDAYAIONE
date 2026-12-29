"""Synthetic desktop video inputs and isolated KIE protocol checks."""
import json
import shutil
import subprocess
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from services.desktop_inference import InferenceError
from services.desktop_video_provider import DesktopVideoProvider, VideoAsset, VideoReceipt, prepare_video
from services.kie_video_requests import VideoRequest

WAN = 'wan/3-0-video'
REF = 'kling-4.0/reference-to-video'
KEY = 'kling-4.0/keyframe-to-video'
URL = 'https://tempfile.aiquickdraw.com/file.mp4?token=private'


def image(kind='image'):
    buf = BytesIO()
    Image.new('RGB', (16, 16), 'green').save(buf, 'PNG')
    return VideoAsset(kind, buf.getvalue(), 'image/png')


def prepare(assets, model=WAN, **kwargs):
    return prepare_video(VideoRequest(model=model, prompt='商品展示', sound=True, **kwargs), assets)


@pytest.mark.parametrize('model,assets', [
    (WAN, [image(), image()]), (WAN, [image('end_image')]),
    (WAN, [image('keyframe')]), (WAN, [image('reference_image')] * 11),
    (WAN, [VideoAsset('image', b'https://example.org', 'image/jpeg')]),
    (WAN, [VideoAsset('reference_video', b'#EXTM3U', 'video/mp4')]),
    (WAN, [VideoAsset('reference_audio', b'bad', 'audio/mpeg')]),
    (REF, [image()]), (KEY, [image('reference_image')]), ('wan/3-0-video-prime', []),
])
def test_invalid_materials(model, assets):
    with pytest.raises(ValueError):
        prepare(assets, model)


@pytest.mark.parametrize('field', ['image_url', 'end_image_url', 'reference_image_urls',
                                   'reference_video_urls', 'reference_audio_urls', 'keyframe_urls'])
def test_external_media_never_accepted(field):
    with pytest.raises(ValueError):
        prepare([], **{field: ['https://example.org'] if field.endswith('s') else 'https://example.org'})


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg')
def test_server_measures_video_and_audio(tmp_path):
    assets = []
    for source, suffix, kind, mime in [('color=white:s=64x64', 'mp4', 'reference_video', 'video/mp4'),
                                        ('anullsrc', 'wav', 'reference_audio', 'audio/wav')]:
        path = tmp_path / ('test.' + suffix)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', source, '-t', '2', str(path)],
                       check=True, timeout=10)
        assets.append(VideoAsset(kind, path.read_bytes(), mime))
    assert prepare(assets).video_seconds == [Decimal('2')]
    assert prepare(assets[:1], REF).request.upstream()['keep_original_sound'] is False
    with pytest.raises(ValueError):
        prepare(assets, duration_seconds=29)


def setup_provider(body):
    calls = []

    def handle(req):
        calls.append(req)
        if body is None:
            raise httpx.ReadTimeout('sensitive')
        return httpx.Response(200, json=body)

    op, storage = AsyncMock(), AsyncMock()
    op.request_id = uuid4()
    storage.put.side_effect = lambda key, ref: 'https://bucket.example/' + key + '?signature=secret'
    return DesktopVideoProvider('fake', storage, transport=httpx.MockTransport(handle)), op, calls


@pytest.mark.asyncio
@pytest.mark.parametrize('model,kinds', [(KEY, ['image', 'keyframe', 'end_image']),
                                          (REF, ['reference_image'] * 3), (WAN, ['image', 'end_image'])])
async def test_only_signed_assets_submitted_once(model, kinds):
    provider, op, calls = setup_provider({'code': 200, 'data': {'taskId': 't1'}})
    prepared = prepare([image(kind) for kind in kinds], model)
    assert await provider.submit(op, prepared, op.check) == 't1'
    assert len(calls) == 1 and calls[0].method == 'POST'
    assert b'private.invalid' not in calls[0].content
    payload = json.loads(calls[0].content)
    assert payload['model'] == model
    for i in range(len(kinds)):
        assert f'https://bucket.example/desktop-input/{op.request_id.hex}/{i}?signature=secret' in str(payload)
    op.dispatch.assert_awaited_once()
    op.accepted.assert_awaited_once_with('t1')
    op.failed.assert_not_awaited()
    provider.storage.cleanup.assert_not_awaited()
    await provider.cleanup(op.request_id)
    assert len(provider.storage.cleanup.await_args.args[0]) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [None, {'code': 200, 'data': {}}, {'code': 500},
                                  {'code': 400, 'data': {'taskId': 't1'}}])
async def test_post_uncertainty_preserves_reservation(body):
    provider, op, calls = setup_provider(body)
    with pytest.raises(InferenceError) as exc:
        await provider.submit(op, prepare([image()]), op.check)
    assert exc.value.code == 'submission_unknown' and len(calls) == 1
    op.failed.assert_not_awaited()
    op.uncertain.assert_awaited_once()
    provider.storage.cleanup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('revoke', [True, False])
async def test_explicit_rejection_or_revocation(revoke):
    provider, op, calls = setup_provider({'code': 422})
    if revoke:
        op.check.side_effect = InferenceError(403, 'model_forbidden', '拒绝')
    with pytest.raises(InferenceError) as exc:
        await provider.submit(op, prepare([image()]), op.check)
    assert exc.value.status == (403 if revoke else 502)
    assert len(calls) == int(not revoke)
    op.failed.assert_awaited_once()
    provider.storage.cleanup.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('url', [URL, 'http://tempfile.aiquickdraw.com/v', URL.replace('com/', 'com:444/'),
                                 'https://tempfile.aiquickdraw.com@attacker.invalid/a', URL + '#fragment'])
async def test_poll_validates_link_and_cost(url):
    record = dict(taskId='t1', model=WAN, state='success', creditsConsumed='1.26',
                  resultJson=json.dumps({'resultUrls': [url]}))
    provider, _, calls = setup_provider({'code': 200, 'data': record})
    receipt = await provider.query('t1', WAN)
    assert receipt == VideoReceipt('success', Decimal('1.26'), URL if url == URL else None)
    assert 'token' not in repr(receipt)
    assert len(calls) == 1 and calls[0].method == 'GET' and calls[0].url.params['taskId'] == 't1'


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [{'taskId': 'other'}, {'model': REF}, {'state': 'unknown'}])
async def test_mismatched_receipt(change):
    record = dict(taskId='t1', model=WAN, state='fail', creditsConsumed=0)
    provider, *_ = setup_provider({'code': 200, 'data': {**record, **change}})
    with pytest.raises(InferenceError):
        await provider.query('t1', WAN)


@pytest.mark.asyncio
@pytest.mark.parametrize('raw,expected', [(True, None), ('NaN', None), (None, None), (-1, None),
                                          ('1_000', None), (0, Decimal(0)), (0.25, Decimal('0.25'))])
async def test_failed_job_preserves_real_charge_only(raw, expected):
    record = dict(taskId='t1', model=WAN, state='fail', creditsConsumed=raw)
    provider, *_ = setup_provider({'code': 200, 'data': record})
    assert await provider.query('t1', WAN) == VideoReceipt('fail', expected)


@pytest.mark.asyncio
async def test_accepted_but_ledger_write_interrupted_never_refunds():
    provider, op, calls = setup_provider({'code': 200, 'data': {'taskId': 't1'}})
    op.accepted.side_effect = RuntimeError('sensitive')
    with pytest.raises(InferenceError) as exc:
        await provider.submit(op, prepare([]), op.check)
    assert exc.value.code == 'submission_unknown' and len(calls) == 1
    assert 'sensitive' not in str(exc.value)
    op.failed.assert_not_awaited()
    op.uncertain.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_upload_error_cleans_all_keys_before_dispatch():
    provider, op, calls = setup_provider(None)
    provider.storage.put.side_effect = ['https://bucket.example/a', RuntimeError('secret')]
    with pytest.raises(InferenceError) as exc:
        await provider.submit(op, prepare([image(), image('end_image')]), op.check)
    assert 'secret' not in str(exc.value) and not calls
    op.dispatch.assert_not_awaited()
    op.failed.assert_awaited_once()
    provider.storage.cleanup.assert_awaited_once_with([f'desktop-input/{op.request_id.hex}/{i}' for i in range(2)])
