"""Versioned public KIE rates, not supplier quotes. No network or account writes."""
from datetime import datetime
from decimal import Decimal

from services.kie_video_models import CATALOG
from services.kie_video_requests import ReferenceVideoMetadata, VideoRequest, request_fingerprint

PRICING_VERSION = 'kie-public-2026-12-11-v1'
VERIFIED_AT = '2026-12-11T00:00:00+08:00'
EXPIRES_AT = '2026-12-18T00:00:00+08:00'
USD_PER_CREDIT = Decimal('0.005')
SOURCES = {
    'kling26': 'https://kie.ai/kling-2-6', 'kling30': 'https://kie.ai/kling-3-0',
    'wan3': 'https://kie.ai/wan3.0-video', 'wanprime': 'https://kie.ai/wan3.0-video-prime',
    'wanflash': 'https://kie.ai/wan-2-6-flash', 'kling4': 'https://kie.ai/kling-4-0',
    'klingflash': 'https://kie.ai/kling-4-0-flash', 'happywan': 'https://kie.ai/happywan',
}
# Rate strings intentionally retain published credit precision. Conflicts never pick a winner.
RATES = {
    'kling-2.6/text-to-video': {'kind': 'kling26', 'source': SOURCES['kling26']},
    'kling-2.6/image-to-video': {'kind': 'kling26', 'source': SOURCES['kling26']},
    'kling-3.0/video': {'kind': 'kling30', 'source': SOURCES['kling30']},
    'wan/3-0-video': {'kind': 'sum', 'output': ['8', '16', '32'], 'source': SOURCES['wan3']},
    'wan/3-0-video-prime': {'kind': 'sum', 'output': [None, '25.2', '50.4'], 'source': SOURCES['wanprime']},
    'wan/2-6-flash-image-to-video': {'kind': 'wanflash', 'source': SOURCES['wanflash']},
    'kling-4.0/reference-to-video': {'kind': 'kling4', 'source': SOURCES['kling4']},
    'kling-4.0/keyframe-to-video': {'kind': 'kling4', 'source': SOURCES['kling4']},
    'kling-4.0/flash-reference-to-video': {'kind': 'klingflash', 'source': SOURCES['klingflash']},
    'kling-4.0/flash-keyframe-to-video': {'kind': 'klingflash', 'source': SOURCES['klingflash']},
    'happywan/video': {'kind': 'sum', 'output': ['10', '20', '40'], 'source': SOURCES['happywan']},
    'happywan/video-prime': {'kind': 'sum', 'output': ['13.6', '28', '56'],
                           'input': ['8.16', '16.8', '33.6'], 'source': SOURCES['happywan']},
}


def amount(value):
    return format(Decimal(value), 'f')


def estimate_dimensions(model, duration, resolution, sound, *, video_count=0, input_seconds=None,
                        declared=False, fractional=False, dynamic_range=None, now=None, window=None):
    """Price validated dimensions. Callers validate capabilities/media identity first."""
    version, verified, expires = window or (PRICING_VERSION, VERIFIED_AT, EXPIRES_AT)
    rule = RATES.get(model)
    result = {'status': 'complete', 'estimated_credits': None, 'estimated_usd': None,
              'confidence': 'declared_media_estimate' if declared else 'public_rate_estimate',
              'pricing_version': version, 'verified_at': verified, 'expires_at': expires,
              'sources': [rule['source']] if rule else [], 'missing_inputs': [], 'breakdown': [],
              'warnings': ['官方公开价表估算，非实时供应商报价或锁价；实际输出时长、扣费取整及充值成本可能不同。最终以creditsConsumed为准。']}
    if declared:
        result['warnings'].append('参考视频时长由用户声明，未由服务端核验；本总价仅在声明成立时适用。')
    elif video_count:
        result['warnings'].append('参考视频时长由客户端报告实测，服务端未下载或独立核验。')
    instant = now or datetime.now().astimezone()
    if not rule:
        result.update(status='unavailable', reason='PRICE_NOT_AVAILABLE')
        return result
    if instant < datetime.fromisoformat(verified) or instant >= datetime.fromisoformat(expires):
        result.update(status='unavailable', reason='PRICE_STALE')
        result['warnings'].append('价表不在核对有效期内，需重新核对，不能使用旧总价排序或通过估算预算。')
        return result
    if video_count and input_seconds is None:
        result['status'] = 'partial'
        result['missing_inputs'].append('reference_video_metadata: 每个视频对应的真实时长及来源')
    if duration == -1:
        result['status'] = 'partial'
        result['missing_inputs'].append('编辑模式实际输出计费时长（不能猜测与源片相同）')
    if fractional:
        result['status'] = 'partial'
        result['warnings'].append('参考素材含小数秒，供应商取整规则未核实；不返回猜测总价。')
    resolution = resolution or CATALOG[model].get('default_resolution')
    kind = rule['kind']
    output_rate = input_rate = None
    formula = ''
    units = Decimal(duration) if duration > 0 else None
    if kind == 'kling26':
        task_price = Decimal({5: '63', 10: '126'}[duration]) * (2 if sound else 1)
        result['breakdown'].append({'component': 'video_tier', 'quantity': '1', 'unit': 'video',
                                    'rate_credits': amount(task_price), 'estimated_credits': amount(task_price)})
        formula = '时长档位价格 × 声音系数'
    elif kind == 'wanflash':
        rate = Decimal('4' if resolution == '720p' else '6') * (2 if sound else 1)
        task_price = rate * duration
        result['breakdown'].append({'component': 'video_tier', 'quantity': '1', 'unit': 'video',
                                    'rate_credits': amount(task_price), 'estimated_credits': amount(task_price),
                                    'duration_seconds': duration})
        formula = '已公布5/10/15秒档位价格（分辨率、声音）'
    elif kind == 'kling30':
        output_rate = Decimal({'720p': ('15.1', '22.7'), '1080p': ('20.2', '30.2'), '4k': ('75.5', '75.5')}[resolution][int(sound)])
        formula = '输出秒数 × 单价'
    elif kind in ('kling4', 'klingflash'):
        rates = {'720p': ('28.5', '17'), '1080p': ('42.5', '25.5'), '4k': ('99', '59')} if kind == 'kling4' else {'720p': ('17', '11.3')}
        output_rate = Decimal(rates[resolution][bool(video_count)])
        if video_count:
            units = Decimal(duration) + max(input_seconds, Decimal(duration)) if input_seconds is not None else None
        formula = '单价 × [输出时长 + max(输入总时长, 输出时长)]' if video_count else '输出秒数 × 单价'
    elif kind == 'sum':
        index = ['480p', '720p', '1080p'].index(resolution)
        raw = rule['output'][index]
        if raw is None:
            result.update(status='unavailable', reason='PUBLISHED_PRICE_CONFLICT')
            result['warnings'].append('Wan Prime 480p官方价卡12.2 credits/s与$0.0612/s精度不一致，未核实前不选一个猜测。')
            return result
        output_rate = Decimal(raw)
        input_rate = Decimal(rule.get('input', rule['output'])[index])
        formula = '输出秒数 × 输出单价 + 输入视频总秒数 × 输入单价'
    if output_rate is not None:
        result['breakdown'].append({'component': 'video_billed_seconds' if kind.startswith('kling') and video_count else 'output_video',
                                    'quantity': amount(units) if units is not None else None, 'unit': 'second',
                                    'rate_credits': amount(output_rate),
                                    'estimated_credits': amount(output_rate * units) if units is not None else None})
    if input_rate is not None and video_count:
        result['breakdown'].append({'component': 'input_video', 'quantity': amount(input_seconds) if input_seconds is not None else None,
                                    'unit': 'second', 'rate_credits': amount(input_rate),
                                    'estimated_credits': amount(input_rate * input_seconds) if input_seconds is not None else None})
    if dynamic_range == 'hdr':
        hdr = Decimal({'1080p': '8.5', '4k': '14'}[resolution])
        result['breakdown'].append({'component': 'hdr_output', 'quantity': str(duration), 'unit': 'second',
                                    'rate_credits': amount(hdr), 'estimated_credits': amount(hdr * duration)})
    result['formula'] = formula
    if result['status'] == 'complete':
        total = sum(Decimal(part['estimated_credits']) for part in result['breakdown'])
        result.update(estimated_credits=amount(total), estimated_usd=amount(total * USD_PER_CREDIT))
    return result


def validate_video_durations(model, output_duration, durations):
    """Only published input limits; no guessed aggregate limit for standard Kling4."""
    family = CATALOG[model]['family']
    low, high, combined = ((2, 20, 20) if model.startswith('kling-4.0/flash') else
                           (2, 30, None) if family == 'kling4ref' else
                           (1, 15, 15) if family == 'wan3' else (2, 45, 45))
    total = sum(durations, Decimal(0))
    if any(not low <= d <= high for d in durations) or (combined is not None and total > combined):
        raise ValueError('Reference video durations exceed provider input limits')
    limit = 30 if family == 'wan3' else 90 if family == 'happywan' else None
    if limit and output_duration != -1 and total + output_duration > limit:
        raise ValueError('Input plus output duration exceeds model total-duration limit')


def metadata_dimensions(request, metadata):
    urls = request.reference_video_urls or []
    rows = [ReferenceVideoMetadata.model_validate(item) for item in metadata or []]
    if len({r.index for r in rows}) != len(rows):
        raise ValueError('Duplicate reference video metadata index')
    for row in rows:
        if row.index >= len(urls) or row.url != urls[row.index]:
            raise ValueError('Reference metadata must match the exact URL and array index')
    durations = [r.duration_seconds for r in rows]
    total = sum(durations, Decimal(0)) if len(rows) == len(urls) else None
    if rows:
        validate_video_durations(request.model, request.duration_seconds if request.duration_seconds is not None else CATALOG[request.model]['default_duration'], durations)
    return rows, total, any(r.source == 'user_declared' for r in rows), any(d != d.to_integral_value() for d in durations)


def estimate_request(request, metadata=None, *, now=None):
    request = VideoRequest.model_validate(request)
    upstream = request.upstream()
    rows, total, declared, fractional = metadata_dimensions(request, metadata)
    c = CATALOG[request.model]
    result = estimate_dimensions(request.model, request.duration_seconds if request.duration_seconds is not None else c['default_duration'],
                                 request.resolution, request.sound, video_count=len(request.reference_video_urls or []),
                                 input_seconds=total, declared=declared, fractional=fractional,
                                 dynamic_range=request.dynamic_range, now=now)
    from services.kie_video_output_spec import output_expectation
    result['output_expectation'] = output_expectation(request.model, resolution=request.resolution, aspect_ratio=request.aspect_ratio,
        has_first_frame=bool(request.image_url), has_last_frame=bool(request.end_image_url),
        keyframe_count=len(request.keyframe_urls or []), reference_task_type=request.reference_task_type)
    result.update(model=request.model, normalized_input=upstream,
                  request_fingerprint=request_fingerprint(request.model, upstream),
                  reference_video_metadata=[r.model_dump(mode='json') for r in rows])
    if result['status'] == 'complete':
        result['next_call'] = {'tool': 'create_video', 'arguments': {
            **request.arguments(), 'reference_video_metadata': result['reference_video_metadata']},
            'missing_arguments': ['request_key'], 'guidance': '为真实新创作生成新request_key；估价不构成生成授权。'}
    else:
        result['next_call'] = None
    return result


def enforce_estimated_budget(estimate, maximum):
    if maximum is None:
        return
    value = Decimal(str(maximum))
    if not value.is_finite() or value <= 0:
        raise ValueError('max_estimated_credits must be finite and positive')
    if estimate['status'] != 'complete' or estimate['confidence'] == 'declared_media_estimate':
        raise ValueError('Cannot enforce estimated budget: price or media duration is uncertain; no generation submitted')
    if Decimal(estimate['estimated_credits']) > value:
        raise ValueError('Estimated cost exceeds max_estimated_credits; no generation submitted')
