"""Published-rate arithmetic and real MCP recommendation → estimate → create contracts."""
from datetime import datetime
from decimal import Decimal
import json
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from services import kie_video_mcp as service
from services import kie_video_pricing as pricing
from services.kie_video_models import CATALOG, MODELS
from services.kie_video_requests import VideoRequest, request_fingerprint
from tests.test_kie_video_model_guides import isolated, content, CASES

IMAGE = 'https://cdn.example.test/product.png'
VIDEO = 'https://cdn.example.test/source.mp4'


@pytest.fixture(autouse=True)
def checked_time(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat('2026-12-11T12:00:00+08:00')
    monkeypatch.setattr(pricing, 'datetime', Clock)


def args_for(model, **options):
    args = {'model': model, 'prompt': 'A product rotates slowly', 'sound': CATALOG[model]['audio'] == 'native_requires_opt_in'}
    if CATALOG[model]['image'] == 'required':
        args['image_url'] = IMAGE
    args.update(options)
    return args


def metadata(url=VIDEO, duration='5', source='client_measured', index=0):
    return {'index': index, 'url': url, 'duration_seconds': duration, 'source': source}


async def quote(args, media=None):
    return content(await service.mcp.call_tool('estimate_video_cost', {'input': args, 'reference_video_metadata': media}))


RATE_CASES = []
for model in ('kling-2.6/text-to-video', 'kling-2.6/image-to-video'):
    for duration, base in ((5, '63'), (10, '126')):
        for sound in (False, True):
            RATE_CASES.append((model, {'duration_seconds': duration, 'sound': sound}, Decimal(base) * (2 if sound else 1)))
for res, rates in [('720p', ('15.1', '22.7')), ('1080p', ('20.2', '30.2')), ('4k', ('75.5', '75.5'))]:
    for sound in (False, True):
        RATE_CASES.append(('kling-3.0/video', {'duration_seconds': 7, 'resolution': res, 'sound': sound}, Decimal(rates[int(sound)]) * 7))
for res, rate in [('720p', 4), ('1080p', 6)]:
    for duration in (5, 10, 15):
        for sound in (False, True):
            RATE_CASES.append(('wan/2-6-flash-image-to-video', {'duration_seconds': duration, 'resolution': res, 'sound': sound}, Decimal(rate * duration * (2 if sound else 1))))
for model, rates in [('wan/3-0-video', ('8', '16', '32')), ('wan/3-0-video-prime', (None, '25.2', '50.4')),
                     ('happywan/video', ('10', '20', '40')), ('happywan/video-prime', ('13.6', '28', '56'))]:
    for res, rate in zip(('480p', '720p', '1080p'), rates):
        if rate:
            for sound in (False, True):
                RATE_CASES.append((model, {'resolution': res, 'sound': sound}, Decimal(rate) * 5))
for model in [m for m in MODELS if m.startswith('kling-4.0/')]:
    for res, rate in [('720p', '17' if 'flash' in model else '28.5'), ('1080p', '42.5'), ('4k', '99')]:
        if 'flash' in model and res != '720p':
            continue
        RATE_CASES.append((model, {'resolution': res, 'duration_seconds': 10}, Decimal(rate) * 10))
        if res != '720p':
            RATE_CASES.append((model, {'resolution': res, 'duration_seconds': 10, 'dynamic_range': 'hdr'},
                               (Decimal(rate) + Decimal('8.5' if res == '1080p' else '14')) * 10))


@pytest.mark.parametrize('model,options,expected', RATE_CASES)
async def test_published_output_rates_through_real_mcp(isolated, model, options, expected):
    result = await quote(args_for(model, **options))
    assert result['status'] == 'complete', result
    assert Decimal(result['estimated_credits']) == expected
    assert Decimal(result['estimated_usd']) == expected * Decimal('0.005')
    assert result['pricing_version'] and result['sources'] and result['warnings']
    assert 'exact' not in result['confidence']
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


@pytest.mark.parametrize('model', ['kling-4.0/reference-to-video', 'kling-4.0/flash-reference-to-video'])
@pytest.mark.parametrize('input_duration,billed', [(5, 20), (10, 20), (15, 25)])
async def test_kling_reference_billing_short_equal_long_inputs(isolated, model, input_duration, billed):
    result = await quote(args_for(model, duration_seconds=10, reference_video_urls=[VIDEO]), [metadata(duration=input_duration)])
    assert result['status'] == 'complete'
    assert Decimal(result['estimated_credits']) == Decimal('11.3' if 'flash' in model else '17') * billed
    assert result['breakdown'][0]['quantity'] == str(billed)


@pytest.mark.parametrize('model,res,output_rate,input_rate', [
    ('wan/3-0-video', '720p', '16', '16'), ('wan/3-0-video-prime', '1080p', '50.4', '50.4'),
    ('happywan/video', '1080p', '40', '40'), ('happywan/video-prime', '480p', '13.6', '8.16'),
    ('happywan/video-prime', '720p', '28', '16.8'), ('happywan/video-prime', '1080p', '56', '33.6'),
])
async def test_distinct_input_output_rates_and_multiple_videos(isolated, model, res, output_rate, input_rate):
    urls = [VIDEO, VIDEO + '?second=1']
    result = await quote(args_for(model, resolution=res, reference_video_urls=urls),
                         [metadata(duration=3), metadata(url=urls[1], index=1, duration=4)])
    assert result['status'] == 'complete'
    assert Decimal(result['estimated_credits']) == 5 * Decimal(output_rate) + 7 * Decimal(input_rate)


@pytest.mark.parametrize('model', MODELS)
async def test_every_model_default_normalization_matches_create(isolated, model):
    args = args_for(model)
    estimate = await quote(args)
    assert estimate['status'] == 'complete'
    next_call = estimate['next_call']
    create = {**next_call['arguments'], 'request_key': 'default-linkage-request'}
    result = content(await service.mcp.call_tool(next_call['tool'], create))
    sent = isolated[2].call_args.kwargs['json']
    assert sent['input'] == estimate['normalized_input']
    assert request_fingerprint(model, sent['input']) == estimate['request_fingerprint']
    assert 'next_call' not in result['estimate']
    assert result['estimate']['estimated_credits'] == estimate['estimated_credits']
    assert result['estimate']['request_fingerprint'] == estimate['request_fingerprint']
    assert 'reference_video_metadata' not in sent and 'estimate' not in sent
    isolated[2].assert_awaited_once()


def recommendation_args(args):
    sources = []
    for field, typ, role in [('image_url', 'image', 'first_frame'), ('end_image_url', 'image', 'last_frame'),
                             ('keyframe_urls', 'image', 'keyframe'), ('reference_image_urls', 'image', 'reference'),
                             ('reference_video_urls', 'video', 'reference'), ('reference_audio_urls', 'audio', 'reference')]:
        value = args.get(field)
        if value:
            urls = value if isinstance(value, list) else [value]
            if typ == 'video':
                for url in urls:
                    sources.append({'type': typ, 'role': role, 'urls': [url], 'duration_seconds': '5', 'duration_source': 'client_measured'})
            else:
                sources.append({'type': typ, 'role': role, 'urls': urls, 'count': len(urls)})
    operation = {'edit': 'video-edit', 'extend': 'video-extend'}.get(args.get('reference_task_type'))
    operation = operation or ('reference-to-video' if any(s['role'] == 'reference' for s in sources) else 'image-to-video' if sources else 'text-to-video')
    return {'task': args['prompt'], 'prompt': args['prompt'], 'operation': operation, 'sources': sources,
            'requested_model': args['model'], 'audio_mode': 'native' if args['sound'] else 'none',
            **{key: args[key] for key in ('duration_seconds', 'aspect_ratio', 'resolution', 'dynamic_range') if key in args}}


@pytest.mark.parametrize('model,example', CASES, ids=[f'{m}:{e["id"]}' for m, e in CASES])
async def test_all_52_cases_recommend_estimate_create_linkage(isolated, model, example):
    args = {k: v for k, v in example['create_video']['arguments'].items() if k != 'request_key'}
    # Public sample URL syntax is valid for validators; no external file is fetched.
    rec = content(await service.mcp.call_tool('recommend_video_model', recommendation_args(args)))
    assert rec['decision_status'] == 'selected', rec
    assert rec['model'] == model
    assert all('next_call' not in c['estimate'] for c in rec['candidates'])
    assert rec['example_tool']['arguments']['example_id'] == example['id'] or example['id'] in ('requested-audio', 'middle-frames-hdr')
    assert set(rec['input_contract']['input_schema']['properties']) >= args.keys()
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    estimate = content(await service.mcp.call_tool(rec['next_call']['tool'], rec['next_call']['arguments']))
    assert estimate['normalized_input'] == VideoRequest(**args).upstream()
    if args.get('reference_task_type') == 'edit':
        assert estimate['status'] == 'partial' and estimate['estimated_credits'] is None and estimate['next_call'] is None
        create = {**args, 'reference_video_metadata': rec['next_call']['arguments']['reference_video_metadata']}
    else:
        assert estimate['status'] == 'complete', estimate
        create = estimate['next_call']['arguments']
    result = content(await service.mcp.call_tool('create_video', {**create, 'request_key': 'case-linkage-request'}))
    assert result['estimate']['request_fingerprint'] == estimate['request_fingerprint']
    assert result['estimate']['status'] == estimate['status']
    assert isolated[2].call_args.kwargs['json']['input'] == estimate['normalized_input']
    isolated[2].assert_awaited_once()


@pytest.mark.parametrize('args,media,status,reason', [
    (args_for('wan/3-0-video-prime', resolution='480p'), None, 'unavailable', 'PUBLISHED_PRICE_CONFLICT'),
    (args_for('wan/3-0-video', reference_video_urls=[VIDEO]), None, 'partial', None),
    (args_for('happywan/video', reference_video_urls=[VIDEO], reference_task_type='edit', duration_seconds=-1, aspect_ratio='adaptive'), [metadata()], 'partial', None),
    (args_for('wan/3-0-video', reference_video_urls=[VIDEO]), [metadata(duration='5.25')], 'partial', None),
])
async def test_uncertain_prices_are_not_guessed_and_block_estimated_budget(isolated, args, media, status, reason):
    result = await quote(args, media)
    assert result['status'] == status and result['estimated_credits'] is None and result['estimated_usd'] is None
    assert result['next_call'] is None
    assert result.get('reason') == reason
    with pytest.raises(ToolError, match='uncertain'):
        await service.mcp.call_tool('create_video', {**args, 'request_key': 'unknown-budget-request',
                                                    'reference_video_metadata': media, 'max_estimated_credits': '9999'})
    isolated[2].assert_not_awaited()
    assert not isolated[0].rows


@pytest.mark.parametrize('media', [[metadata(index=1)], [metadata(url=VIDEO+'wrong')], [metadata(), metadata()],
                                   [metadata(duration=0)], [metadata(duration=-1)], [metadata(duration='NaN')],
                                   [metadata(duration='Infinity')], [metadata(duration='200')]])
async def test_invalid_metadata_never_creates_a_task(isolated, media):
    args = args_for('wan/3-0-video', reference_video_urls=[VIDEO])
    try:
        result = await quote(args, media)
        assert result['status'] == 'invalid_input'
    except ToolError:
        pass  # Type validation errors are MCP tool errors; no partial quote is invented.
    with pytest.raises(ToolError):
        await service.mcp.call_tool('create_video', {**args, 'reference_video_metadata': media, 'request_key': 'invalid-metadata-request'})
    isolated[2].assert_not_awaited()
    assert not isolated[0].rows


async def test_declared_media_is_conditional_and_cannot_pass_budget(isolated):
    args = args_for('wan/3-0-video', reference_video_urls=[VIDEO])
    media = [metadata(source='user_declared')]
    result = await quote(args, media)
    assert result['status'] == 'complete' and result['confidence'] == 'declared_media_estimate'
    assert any('声明' in w for w in result['warnings'])
    with pytest.raises(ToolError, match='uncertain'):
        await service.mcp.call_tool('create_video', {**args, 'reference_video_metadata': media,
                                                    'request_key': 'declared-budget-request', 'max_estimated_credits': '999'})
    isolated[2].assert_not_awaited()


async def test_changed_sound_reprices_before_budget_and_same_key_recovers_after_expiry(isolated, monkeypatch):
    args = args_for('kling-2.6/text-to-video')
    first_quote = await quote(args)
    assert first_quote['estimated_credits'] == '63'
    with pytest.raises(ToolError, match='exceeds'):
        await service.mcp.call_tool('create_video', {**args, 'sound': True, 'request_key': 'budget-changed-sound', 'max_estimated_credits': '70'})
    assert not isolated[0].rows
    result = content(await service.mcp.call_tool('create_video', {**args, 'request_key': 'budget-stable-request', 'max_estimated_credits': '63'}))
    monkeypatch.setattr(pricing, 'EXPIRES_AT', '2026-12-10T00:00:00+08:00')
    recovered = content(await service.mcp.call_tool('create_video', {**args, 'request_key': 'budget-stable-request', 'max_estimated_credits': '1'}))
    assert recovered['task_id'] == result['task_id'] and recovered['reused']
    with pytest.raises(ToolError, match='uncertain'):
        await service.mcp.call_tool('create_video', {**args, 'request_key': 'expired-budget-request', 'max_estimated_credits': '9999'})
    stale = await quote(args)
    assert stale['status'] == 'unavailable' and stale['reason'] == 'PRICE_STALE' and stale['estimated_credits'] is None
    isolated[2].assert_awaited_once()


@pytest.mark.parametrize('operation,sources,options,expected', [
    ('image-to-video', [{'type': 'image'}], {'requested_model': 'kling-4.0/flash-keyframe-to-video'}, 'incompatible_requested_model'),
    ('image-to-video', [{'type': 'image', 'role': 'first_frame'}, {'type': 'image', 'role': 'last_frame'}],
     {'requested_model': 'kling-4.0/flash-keyframe-to-video', 'audio_mode': 'native'}, 'incompatible_requested_model'),
    ('text-to-video', [], {'dynamic_range': 'hdr', 'resolution': '1080p', 'audio_mode': 'native'}, 'selected'),
    ('video-edit', [{'type': 'video'}], {'duration_seconds': -1, 'aspect_ratio': 'adaptive'}, 'selected'),
    ('video-extend', [{'type': 'video'}], {'aspect_ratio': 'adaptive'}, 'selected'),
    ('text-to-video', [], {'requested_model': 'bytedance/seedance-2-5'}, 'incompatible_requested_model'),
    (None, [], {}, 'needs_info'),
    ('text-to-video', [], {'duration_seconds': 99}, 'no_match'),
])
async def test_recommendation_constraints_and_no_silent_substitution(isolated, operation, sources, options, expected):
    result = content(await service.mcp.call_tool('recommend_video_model', {'task': 'A product video', 'operation': operation, 'sources': sources, **options}))
    assert result['decision_status'] == expected, result
    if result['model']:
        if operation in ('video-edit', 'video-extend'):
            assert result['model'].startswith('happywan/')
        if options.get('dynamic_range'):
            assert result['model'] in ('kling-4.0/reference-to-video', 'kling-4.0/keyframe-to-video')
        if sources and not any(s.get('urls') for s in sources):
            assert result['next_call']['tool'] == 'get_video_model_example'
            assert all('create_arguments' not in c for c in result['candidates'])
    isolated[1].assert_not_awaited()
    isolated[2].assert_not_awaited()
    isolated[4].assert_not_called()


async def test_cheapest_selection_keeps_same_resolution_and_needs_complete_prices(isolated):
    result = content(await service.mcp.call_tool('recommend_video_model', {'task': 'A product video', 'operation': 'image-to-video',
                  'sources': [{'type': 'image', 'urls': [IMAGE]}], 'resolution': '720p', 'priority': 'cost'}))
    assert result['decision_status'] == 'selected' and result['model'] == 'wan/2-6-flash-image-to-video'
    assert result['estimate']['estimated_credits'] == '20'
    assert result['next_call']['arguments']['input']['resolution'] == '720p'
    unresolved = content(await service.mcp.call_tool('recommend_video_model', {'task': 'A product video', 'operation': 'text-to-video',
                          'resolution': '480p', 'priority': 'cost'}))
    assert unresolved['decision_status'] == 'needs_info' and unresolved['next_call'] is None
    isolated[2].assert_not_awaited()


async def test_quality_speed_are_not_measured_guarantees(isolated):
    for priority in ('quality', 'speed'):
        result = content(await service.mcp.call_tool('recommend_video_model', {'task': 'A video', 'operation': 'text-to-video', 'priority': priority}))
        assert result['decision_status'] == 'selected'
        assert any('不保证' in w or '不是' in w for w in result['warnings'])
        if priority == 'quality':
            assert result['unverified_requirements']


@pytest.mark.parametrize('args,media', [
    (args_for('kling-4.0/reference-to-video', resolution='1080p', dynamic_range='hdr', duration_seconds=10,
              reference_video_urls=[VIDEO]), [metadata(duration=5)]),
    (args_for('kling-4.0/reference-to-video', resolution='4k', dynamic_range='hdr', duration_seconds=10,
              reference_video_urls=[VIDEO]), [metadata(duration=15)]),
])
async def test_hdr_addon_only_bills_output_seconds(isolated, args, media):
    result = await quote(args, media)
    assert result['status'] == 'complete'
    hdr = next(p for p in result['breakdown'] if p['component'] == 'hdr_output')
    assert hdr['quantity'] == '10'
    expected = Decimal('25.5') * 20 + Decimal('8.5') * 10 if args['resolution'] == '1080p' else Decimal('59') * 25 + Decimal('14') * 10
    assert Decimal(result['estimated_credits']) == expected


async def test_partial_metadata_validates_each_known_clip_and_missing_total(isolated):
    args = args_for('wan/3-0-video', reference_video_urls=[VIDEO, VIDEO+'?second=1'])
    invalid = await quote(args, [metadata(duration=100)])
    assert invalid['status'] == 'invalid_input'
    partial = await quote(args, [metadata()])
    assert partial['status'] == 'partial' and partial['estimated_credits'] is None


async def test_no_budget_legacy_creation_reports_unknown_price_without_guessing(isolated, monkeypatch):
    monkeypatch.setattr(pricing, 'EXPIRES_AT', '2026-12-10T00:00:00+08:00')
    result = content(await service.mcp.call_tool('create_video', {**args_for('kling-2.6/text-to-video'), 'request_key': 'legacy-no-budget-request'}))
    assert result['estimate']['status'] == 'unavailable'
    assert result['estimate']['estimated_credits'] is None
    isolated[2].assert_awaited_once()


async def test_unknown_rate_and_invalid_final_arguments_never_invent_quote(isolated, monkeypatch):
    monkeypatch.delitem(pricing.RATES, 'kling-2.6/text-to-video')
    result = await quote(args_for('kling-2.6/text-to-video'))
    assert result['reason'] == 'PRICE_NOT_AVAILABLE' and result['estimated_credits'] is None
    invalid = await quote(args_for('kling-2.6/text-to-video', duration_seconds=9))
    assert invalid['status'] == 'invalid_input' and invalid['next_call'] is None
    isolated[2].assert_not_awaited()


async def test_descriptor_duration_rejection_before_urls_exist(isolated):
    result = content(await service.mcp.call_tool('recommend_video_model', {
        'task': 'A video', 'operation': 'reference-to-video', 'requested_model': 'wan/3-0-video',
        'sources': [{'type': 'video', 'duration_seconds': '100', 'duration_source': 'client_measured'}]}))
    assert result['decision_status'] == 'incompatible_requested_model'
    assert 'durations' in result['excluded'][0]['reason']
    isolated[2].assert_not_awaited()


@pytest.mark.parametrize('ceiling', [0, -1, 'NaN', 'Infinity'])
async def test_invalid_budget_cannot_submit(isolated, ceiling):
    with pytest.raises(ToolError):
        await service.mcp.call_tool('create_video', {**args_for('kling-2.6/text-to-video'),
                                                    'request_key': 'invalid-budget-request', 'max_estimated_credits': ceiling})
    isolated[2].assert_not_awaited()
    assert not isolated[0].rows


async def test_duration_change_and_budget_metadata_not_forwarded(isolated):
    args = args_for('wan/2-6-flash-image-to-video', resolution='720p')
    old = await quote(args)
    assert old['estimated_credits'] == '20'
    with pytest.raises(ToolError, match='exceeds'):
        await service.mcp.call_tool('create_video', {**args, 'duration_seconds': 15,
            'request_key': 'changed-duration-request', 'max_estimated_credits': '25'})
    assert not isolated[0].rows
    result = content(await service.mcp.call_tool('create_video', {**args,
        'request_key': 'known-budget-request', 'max_estimated_credits': '20'}))
    assert result['estimate']['estimated_credits'] == '20'
    sent = isolated[2].call_args.kwargs['json']
    assert set(sent) == {'model', 'input', 'callBackUrl'}
    assert 'max_estimated_credits' not in sent['input']
    isolated[2].assert_awaited_once()
