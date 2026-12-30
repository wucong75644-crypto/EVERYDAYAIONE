"""Desktop KIE jobs. Never re-submit a POST whose outcome is uncertain."""
import asyncio
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from uuid import UUID

import httpx

from services.desktop_images import _trusted, checked_image
from services.desktop_inference import InferenceError
from services.desktop_sessions import Denied
from services.kie_video_pricing import validate_video_durations
from services.kie_video_requests import VideoRequest

MODELS = frozenset(('wan/3-0-video', 'kling-4.0/reference-to-video', 'kling-4.0/keyframe-to-video'))
FIELDS = dict(image='image_url', end_image='end_image_url', keyframe='keyframe_urls',
              reference_image='reference_image_urls', reference_video='reference_video_urls',
              reference_audio='reference_audio_urls')
TASK = re.compile(r'[a-zA-Z0-9_-]{1,200}')
MAX_ASSETS = 20


@dataclass(frozen=True)
class VideoAsset:
    kind: str
    content: bytes = field(repr=False)
    mime: str


@dataclass(frozen=True)
class PreparedVideo:
    request: VideoRequest = field(repr=False)
    video_seconds: list[Decimal]
    assets: tuple[VideoAsset, ...]


@dataclass(frozen=True)
class VideoReceipt:
    state: str
    credits: Decimal | None = None
    url: str | None = field(default=None, repr=False)


def probe_reference(asset, *, chat=False, workspace=False):
    # Force a single demuxer, never allow playlists, external tracks or network I/O.
    video = asset.kind == 'reference_video'
    formats = {'video/mp4': 'mov'} if video else {'audio/mpeg': 'mp3', 'audio/wav': 'wav'}
    if asset.mime not in formats or (video and asset.content[4:8] != b'ftyp'):
        raise ValueError('Invalid media type')
    with tempfile.NamedTemporaryFile() as media:
        media.write(asset.content)
        media.flush()
        return _probe_file(media.name, formats[asset.mime], video=video, chat=chat, workspace=workspace)


def probe_workspace_video(path, *, chat):
    """Use the locked, server-resolved NAS path. No second video file in /tmp."""
    with path.open('rb') as stream:
        if stream.read(8)[4:8] != b'ftyp':
            raise ValueError('Invalid media type')
    return _probe_file(path, 'mov', video=True, chat=chat, workspace=True)


def _probe_file(path, demuxer, *, video, chat, workspace):
    command = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
               '-max_alloc', '67108864', '-f', demuxer]
    if video:
        command += ['-enable_drefs', '0']
    entries = 'stream=codec_type:format=duration'
    if chat or workspace:
        # Exclude cover art, require a playable video track with actual packets.
        command += ['-select_streams', 'V', '-count_packets']
        entries = 'stream=codec_type,width,height,nb_read_packets:format=duration:format_tags=major_brand'
    output = subprocess.run(command + ['-show_entries', entries,
                            '-of', 'json', str(path)], capture_output=True, check=True,
                            timeout=6, stdin=subprocess.DEVNULL)
    result = json.loads(output.stdout)
    kinds = {stream['codec_type'] for stream in result['streams']}
    duration = Decimal(result['format']['duration'])
    if (not duration.is_finite() or duration <= 0 or
            ('video' not in kinds if video else kinds != {'audio'})):
        raise ValueError('Invalid reference media')
    if chat or workspace:
        tracks = result['streams']
        brand = result['format']['tags']['major_brand']
        if (brand not in {'isom', 'iso2', 'iso4', 'iso5', 'iso6', 'iso8', 'iso9', 'mp41',
                          'mp42', 'avc1', 'dash', 'MSNV', 'M4V ', 'mp4v'}
                or len(tracks) != 1 or int(tracks[0]['nb_read_packets']) < 1 or (chat and duration > 60)):
            raise ValueError('Invalid MP4')
        width, height = tracks[0]['width'], tracks[0]['height']
        if min(width, height) < 1 or max(width, height) > 3840 or width * height > 3840 * 2160:
            raise ValueError('Invalid dimensions')
    return duration


def _bind(request, assets, urls):
    fields = dict.fromkeys(FIELDS.values())
    for asset, url in zip(assets, urls, strict=True):
        key = FIELDS[asset.kind]
        if key.endswith('_urls'):
            fields[key] = [*(fields[key] or []), url]
        elif fields[key]:
            raise ValueError('Duplicate frame')
        else:
            fields[key] = url
    return request.model_copy(update=fields)


def prepare_video(request: VideoRequest, assets: list[VideoAsset]) -> PreparedVideo:
    if (request.model not in MODELS or any(getattr(request, k) is not None for k in FIELDS.values())
            or len(assets) > MAX_ASSETS or sum(len(a.content) for a in assets) > 60 << 20
            or any(a.kind not in FIELDS or not 0 < len(a.content) <= 50 << 20 for a in assets)):
        raise ValueError('Invalid video inputs')
    bound = _bind(request, assets, [f'https://private.invalid/{i}' for i in range(len(assets))])
    payload = bound.upstream()
    durations = []
    try:
        for asset in assets:
            if asset.kind == 'reference_video':
                durations.append(probe_reference(asset))
            elif asset.kind == 'reference_audio':
                probe_reference(asset)
            else:
                if asset.mime not in ('image/png', 'image/jpeg'):
                    raise ValueError('Unsupported image')
                checked_image(asset.content, asset.mime, 10 << 20)
    except Exception:
        raise ValueError('Invalid or unreadable reference media') from None
    validate_video_durations(request.model, payload['duration'], durations)
    return PreparedVideo(bound, durations, tuple(assets))


def _credits(raw):
    if isinstance(raw, str) and not re.fullmatch(r'[0-9]{1,10}(?:[.][0-9]{1,12})?', raw):
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and 0 <= value <= 10**9 and value.as_tuple().exponent >= -12 else None


class _Rejected(Exception):
    pass


class DesktopVideoProvider:
    def __init__(self, api_key, storage, *, result_hosts=('tempfile.aiquickdraw.com',), transport=None):
        if not api_key or not result_hosts:
            raise ValueError('Missing KIE video configuration')
        self._key, self.storage = api_key, storage
        self._hosts, self._transport = frozenset(result_hosts), transport

    @property
    def result_hosts(self):
        return self._hosts

    async def _call(self, method, endpoint, **kwargs):
        async with httpx.AsyncClient(transport=self._transport, trust_env=False,
                                     follow_redirects=False, timeout=45) as client:
            response = await client.request(method, 'https://api.kie.ai/api/v1/jobs/' + endpoint,
                                            headers={'Authorization': 'Bearer ' + self._key}, **kwargs)
        body = response.json(parse_float=Decimal)
        code, data = body['code'], body.get('data')
        if (code in (400, 401, 402, 403, 422, 429) and response.status_code in (200, code)
                and not data):
            raise _Rejected()
        if response.status_code != 200 or code != 200 or not isinstance(data, dict):
            raise ValueError('Invalid KIE response')
        return data

    async def cleanup(self, request_id):
        prefix = f'desktop-input/{UUID(str(request_id)).hex}/'
        await self.storage.cleanup([prefix + str(i) for i in range(MAX_ASSETS)])

    async def submit(self, op, prepared, reauthorize):
        keys = []
        dispatching = False
        try:
            urls = []
            for i, asset in enumerate(prepared.assets):
                keys.append(f'desktop-input/{UUID(str(op.request_id)).hex}/{i}')
                urls.append(await self.storage.put(keys[-1], asset))
            request = _bind(prepared.request, prepared.assets, urls)
            payload = {'model': request.model, 'input': request.upstream()}
            await reauthorize()
            dispatching = True
            await op.dispatch()
        except (Exception, asyncio.CancelledError) as exc:
            if keys:
                await self.storage.cleanup(keys)
            if not dispatching:
                await op.failed()
            if isinstance(exc, (Denied, InferenceError, asyncio.CancelledError)) or dispatching:
                raise
            raise InferenceError(503, 'provider_unavailable', '视频素材准备失败') from None
        try:
            data = await self._call('POST', 'createTask', json=payload)
            task_id = data['taskId']
            if not isinstance(task_id, str) or not TASK.fullmatch(task_id):
                raise ValueError('Invalid KIE task')
            await op.accepted(task_id)
            return task_id
        except _Rejected:
            await op.failed()
            if keys:
                await self.storage.cleanup(keys)
            raise InferenceError(502, 'provider_rejected', '视频任务未受理') from None
        except (Exception, asyncio.CancelledError) as exc:
            await op.uncertain()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise InferenceError(503, 'submission_unknown', '视频任务受理状态待核对') from None

    async def query(self, provider_id, model_id):
        try:
            if not TASK.fullmatch(provider_id) or model_id not in MODELS:
                raise ValueError('Invalid task')
            data = await self._call('GET', 'recordInfo', params={'taskId': provider_id})
            if data['taskId'] != provider_id or data['model'] != model_id:
                raise ValueError('Task mismatch')
            state = data['state']
            if state in ('waiting', 'queuing', 'generating', 'processing'):
                return VideoReceipt('pending')
            if state not in ('success', 'fail'):
                raise ValueError('Unknown task state')
        except Exception:
            raise InferenceError(503, 'provider_unavailable', '无法核验视频任务') from None
        url = None
        if state == 'success':
            try:
                result = data['resultJson']
                if isinstance(result, str):
                    result = json.loads(result)
                urls = result['resultUrls']
                if isinstance(urls, list) and len(urls) == 1:
                    _trusted(urls[0], self._hosts)
                    url = urls[0]
            except (ValueError, TypeError, KeyError, httpx.InvalidURL):
                pass
        return VideoReceipt(state, _credits(data.get('creditsConsumed')), url)
