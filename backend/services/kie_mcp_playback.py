"""Task-scoped client observations. These never authorize generation, retries or billing."""
import asyncio
import base64
import hashlib
import hmac
import json
import time
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from core.config import get_settings
from core.redis import RedisClient

TTL = 86400
FRESH_SECONDS = 120


class PlaybackObservation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    document_id: str = Field(pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')
    document_started_at_ms: int = Field(ge=1, le=10**15)
    sequence: int = Field(ge=1, le=1_000_000_000)
    event: Literal['attached', 'address_changed', 'loadstart', 'loadedmetadata', 'loadeddata', 'canplay',
                   'playing', 'pause', 'waiting', 'stalled', 'error', 'heartbeat', 'task_update', 'teardown']
    current_src: str = Field(max_length=4096)
    assigned_src: str = Field(max_length=4096)
    ready_state: int = Field(ge=0, le=4)
    network_state: int = Field(ge=0, le=3)
    media_error_code: int | None = Field(default=None, ge=1, le=4)
    video_width: int = Field(ge=0, le=32768)
    video_height: int = Field(ge=0, le=32768)
    current_time: float = Field(ge=0, le=86400, allow_inf_nan=False)
    duration: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    paused: bool
    stage_state: Literal['loading', 'ready', 'error']
    visibility: Literal['visible', 'hidden']


def prefix(local):
    return 'kie-mcp:playback:'+str(UUID(str(local)))


def sign(message):
    key = get_settings().kie_mcp_token
    if not key or len(key) < 32:
        raise ValueError('Playback observation unavailable')
    return base64.urlsafe_b64encode(hmac.new(key.encode(), message.encode(), hashlib.sha256).digest()).decode().rstrip('=')


async def descriptor(local, kind):
    local = str(UUID(str(local)))
    player = str(uuid4())
    issued = int(time.time()*1000)
    expires = issued//1000+TTL
    if kind == 'original':
        async with asyncio.timeout(.5):
            client = await RedisClient.get_client()
            first = await client.set(prefix(local)+':original', json.dumps({'player_id': player, 'issued_at_ms': issued}), nx=True, ex=TTL)
        if not first:
            kind = 'redisplay'
    if kind not in ('original', 'redisplay', 'unbound'):
        raise ValueError('Invalid player kind')
    message = f'kie-playback-v1:{local}:{player}:{kind}:{issued}:{expires}'
    return {'player_id': player, 'kind': kind, 'capability': f'{player}.{kind}.{issued}.{expires}.{sign(message)}',
            'expires_at': expires, 'task_id': local}


def verify(local, capability):
    try:
        local = str(UUID(str(local)))
        player, kind, issued, expires, signature = capability.split('.')
        player = str(UUID(player)); issued = int(issued); expires = int(expires)
        now = time.time()
        if kind not in ('original', 'redisplay', 'unbound') or not now < expires <= now+TTL+1:
            raise ValueError()
        if issued > now*1000+1000 or expires != issued//1000+TTL:
            raise ValueError()
        message = f'kie-playback-v1:{local}:{player}:{kind}:{issued}:{expires}'
        if not hmac.compare_digest(signature, sign(message)):
            raise ValueError()
        return {'player_id': player, 'kind': kind, 'issued_at_ms': issued}
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Invalid or expired playback capability') from None


# Only one original record and two bounded latest-view records per task. Sequence and
# instance ordering are atomic across workers; stale reports cannot regress playback.
SAVE = '''
local incoming=cjson.decode(ARGV[1])
if incoming.kind=='original' then
 local original=redis.call('GET',KEYS[1])
 if not original or cjson.decode(original).player_id~=incoming.player_id then return -1 end
end
local raw=redis.call('GET',KEYS[2])
local previous=raw and cjson.decode(raw) or nil
if previous then
 if previous.player_id==incoming.player_id then
  if previous.document_id==incoming.document_id then
   if previous.sequence>=incoming.sequence then return 0 end
   incoming.preview_loaded_at=previous.preview_loaded_at
   incoming.permanent_loaded_at=previous.permanent_loaded_at
   incoming.permanent_switch_observed_at=previous.permanent_switch_observed_at
  elseif previous.document_started_at_ms>=incoming.document_started_at_ms then return 0 end
 elseif previous.issued_at_ms>incoming.issued_at_ms then return 0 end
end
if incoming.decoded and incoming.source_kind=='preview' and not incoming.preview_loaded_at then
 incoming.preview_loaded_at=incoming.received_at
end
if incoming.decoded and incoming.source_kind=='permanent' then
 incoming.permanent_loaded_at=incoming.permanent_loaded_at or incoming.received_at
 if incoming.preview_loaded_at then
  incoming.permanent_switch_observed_at=incoming.permanent_switch_observed_at or incoming.received_at
 end
end
redis.call('SET',KEYS[2],cjson.encode(incoming),'EX',ARGV[2])
return 1
'''


async def record(local, capability, report, store):
    claim = verify(local, capability)
    row = await store.get(local)
    if not row:
        raise ValueError('Tracked task unavailable')
    allowed = set(row['source_urls'] or []) | set(row['archived_urls'] or [])
    if any(url and url not in allowed for url in (report.current_src, report.assigned_src)):
        raise ValueError('Playback address does not belong to this task')
    decoded = (report.ready_state >= 2 and report.video_width > 0 and report.video_height > 0
               and report.media_error_code is None and report.current_src == report.assigned_src and bool(report.current_src))
    source = ('permanent' if report.current_src and report.current_src in row['archived_urls'] else
              'preview' if report.current_src and report.current_src in row['source_urls'] else 'none')
    value = {**report.model_dump(), **claim, 'received_at': time.time(), 'decoded': decoded, 'source_kind': source}
    async with asyncio.timeout(1):
        client = await RedisClient.get_client()
        accepted = await client.eval(SAVE, 2, prefix(local)+':original', prefix(local)+':'+claim['kind']+':report',
                                     json.dumps(value, allow_nan=False), TTL)
    return {'accepted': accepted == 1, 'stale_or_duplicate': accepted == 0, 'needs_reload': accepted == -1}


def observation_view(value, *, player_id=None):
    if not value or (player_id and value.get('player_id') != player_id):
        return {'status': 'not_observed', 'permanent_switch_observed': False}
    age = max(0, time.time()-value['received_at'])
    failed = value['media_error_code'] is not None or value['stage_state'] == 'error'
    status = ('stale' if age > FRESH_SECONDS or value['event']=='teardown' else 'load_failed' if failed else
              'permanent_loaded' if value['decoded'] and value['source_kind']=='permanent' else
              'preview_loaded' if value['decoded'] else 'loading')
    return {**value, 'status': status, 'age_seconds': round(age, 1),
            'permanent_switch_observed': bool(value.get('permanent_switch_observed_at')),
            'evidence_type': 'client_reported_not_host_attested'}


async def inspect(local):
    try:
        async with asyncio.timeout(1):
            client = await RedisClient.get_client()
            keys = [prefix(local)+suffix for suffix in (':original', ':original:report', ':redisplay:report', ':unbound:report')]
            values = await client.mget(keys)
        original, report, redisplay, unbound = [json.loads(v) if v else None for v in values]
        result = observation_view(report, player_id=original['player_id']) if original else observation_view(None)
        return {'observation_available': True, 'original_player_id': original['player_id'] if original else None,
                'original': result, 'redisplay': observation_view(redisplay), 'unbound': observation_view(unbound),
                'guidance': 'original.status=permanent_loaded confirms the current decoded permanent address. permanent_switch_observed is historical within one document and never overrides current status. Only fresh original-player reports can establish its current source. A redisplay/unbound report cannot prove the original changed. No report/stale is unknown, not playback failure. Client reports are observations, not cryptographic host attestation; never regenerate or bill based on them.'}
    except Exception:
        return {'observation_available': False, 'original': {'status': 'unavailable', 'permanent_switch_observed': False},
                'guidance': 'Client observation storage unavailable; actual playback is unknown. Never regenerate or infer success from server task state.'}
