"""Desktop only. Do not renew unrelated MCP prices."""
from datetime import datetime
from decimal import Decimal, ROUND_CEILING

from services.kie_video_pricing import estimate_dimensions

VIDEO_MODELS = {
    'everydayai-wan-3': ('wan/3-0-video',),
    'everydayai-kling-4': ('kling-4.0/keyframe-to-video', 'kling-4.0/reference-to-video'),
}
VERSION = 'desktop-video-20261228'
WINDOW = (VERSION, '2026-12-28T00:00:00+08:00', '2027-01-27T00:00:00+08:00')


def video_available():
    return datetime.fromisoformat(WINDOW[1]) <= datetime.now().astimezone() < datetime.fromisoformat(WINDOW[2])


def maximum(prepared):
    r = prepared.request
    durations = prepared.video_seconds
    if r.model not in sum(VIDEO_MODELS.values(), ()):
        raise ValueError('Unsupported model')
    result = estimate_dimensions(
        r.model, r.duration_seconds, r.resolution, r.sound, video_count=len(durations),
        input_seconds=sum(durations, Decimal(0)), dynamic_range=r.dynamic_range,
        fractional=any(d != int(d) for d in durations), window=WINDOW)
    if result['status'] != 'complete':
        raise ValueError('Unpriced inputs')
    return int(Decimal(result['estimated_credits']).to_integral_value(rounding=ROUND_CEILING))
