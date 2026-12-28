"""Authenticated quotes and asynchronous desktop video jobs."""
import base64
import hashlib
import json
from decimal import ROUND_CEILING
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool as run

from services.desktop_inference import (
    InferenceError, InferenceRoute, Operation, Principal, _header, _identity, authorize, reserve,
)
from services.desktop_video_price import VERSION, VIDEO_MODELS, maximum
from services.desktop_video_provider import VideoAsset, prepare_video
from services.kie_video_requests import VideoRequest


class Asset(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    kind: Literal['image', 'end_image', 'keyframe', 'reference_image', 'reference_video', 'reference_audio']
    mime: Literal['image/png', 'image/jpeg', 'video/mp4', 'audio/mpeg', 'audio/wav']
    data_base64: str = Field(min_length=1, repr=False)


class VideoInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    model: Literal['everydayai-wan-3', 'everydayai-kling-4']
    prompt: str = Field(min_length=1, max_length=10000)
    duration_seconds: int = Field(default=5, ge=1, le=30)
    sound: bool = False
    resolution: Literal['480p', '720p', '1080p', '4k'] | None = None
    aspect_ratio: Literal['16:9', '9:16', '1:1', '4:3', '3:4', 'adaptive', 'auto', '21:9'] = '16:9'
    dynamic_range: Literal['sdr', 'hdr'] | None = None
    reference_task_type: Literal['reference', 'edit', 'extend'] | None = None
    assets: list[Asset] = Field(default_factory=list, max_length=20)


class ConfirmVideo(VideoInput):
    quote_id: str = Field(pattern='^[a-f0-9]{32}$')
    max_credits: int = Field(gt=0)


class VideoQuote(BaseModel):
    quote_id: str
    max_credits: int
    expires_in: int
    price_version: str


class VideoAccepted(BaseModel):
    request_id: str


class VideoStatus(VideoAccepted):
    phase: str
    actual: int | None
    max_credits: int
    url: str | None


def _prepare(body, model_id):
    args = body.model_dump(exclude={'assets', 'model', 'quote_id', 'max_credits'})
    args['resolution'] = body.resolution or ('720p' if model_id.startswith('wan/') else '1080p')
    assets = [VideoAsset(a.kind, base64.b64decode(a.data_base64, validate=True), a.mime) for a in body.assets]
    prepared = prepare_video(VideoRequest(model=model_id, **args), assets)
    amount = maximum(prepared)
    payload = [VERSION, model_id, args, amount,
               [(a.kind, a.mime, hashlib.sha256(a.content).hexdigest()) for a in assets]]
    return prepared, amount, payload


async def reconcile_video(provider, op, row):
    receipt = await provider.query(row['provider_id'], row['model_id'])
    if row['phase'] == 'confirmed':
        return True, receipt.url if receipt.state == 'success' else None
    cost = receipt.credits
    if receipt.state == 'pending':
        return False, None
    if receipt.state == 'fail' and cost == 0:
        await op.failed()
    elif (receipt.state == 'success' and receipt.url and cost is not None and cost.is_finite()
          and 0 < cost <= row['maximum']):
        await op.finish(int(cost.to_integral_value(rounding=ROUND_CEILING)), {'videos': 1})
    else:
        await op.uncertain()
        return False, None
    await provider.cleanup(op.request_id)
    return True, receipt.url


def video_router(catalog, provider, redis):
    router = APIRouter(prefix='/api/v1/videos', route_class=InferenceRoute)

    async def validate(request, body):
        actor = await authorize(request)
        choices = VIDEO_MODELS[body.model]
        reference = any(a.kind.startswith('reference_') for a in body.assets)
        model = choices[-1] if reference else choices[0]
        if await run(catalog.permits, actor.org_id, actor.user_id, model) is not True:
            raise InferenceError(403, 'model_forbidden', '视频模型未开放')
        try:
            prepared, amount, payload = await run(_prepare, body, model)
        except ValueError:
            raise InferenceError(400, 'invalid_request', '请检查视频参数、素材和参考视频整秒时长') from None
        binding = [actor.org_id, actor.user_id, _header(request, 'idempotency-key'), payload]
        digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        return actor, prepared, amount, payload, digest

    @router.post('/estimate')
    async def estimate(request: Request, body: VideoInput) -> VideoQuote:
        _, _, amount, _, digest = await validate(request, body)
        token = uuid4().hex
        if not await run(redis.set, 'desktop:video:' + token, digest, nx=True, ex=300):
            raise InferenceError(503, 'quote_unavailable', '请重新报价')
        return VideoQuote(quote_id=token, max_credits=amount, expires_in=300, price_version=VERSION)

    @router.post('/generations', status_code=202)
    async def generate(request: Request, body: ConfirmVideo) -> VideoAccepted:
        actor, prepared, amount, payload, digest = await validate(request, body)
        stored = await run(redis.get, 'desktop:video:' + body.quote_id)
        if body.max_credits != amount or stored not in (digest, digest.encode()):
            raise InferenceError(409, 'quote_invalid', '报价已过期或内容已变更，请重新确认')
        op = await reserve(request, actor, body.model, prepared.request.model, payload, amount)
        await provider.submit(op, prepared, op.check)
        return VideoAccepted(request_id=op.request_id)

    @router.get('/{request_id}')
    async def status(request: Request, request_id: UUID) -> VideoStatus:
        actor = await authorize(request)
        ledger = request.app.state.desktop_inference.ledger
        row = await run(ledger.video_operation, actor, request_id)
        async def check_read():
            if await run(catalog.can_read_video, actor.org_id, actor.user_id, row['model_id']) is not True:
                raise InferenceError(403, 'model_forbidden', '视频模型未授权')

        await check_read()
        url = None
        if row['provider_id'] and row['phase'] != 'refunded':
            op = Operation(ledger, Principal(actor.org_id, actor.user_id, str(request_id)))
            _, url = await reconcile_video(provider, op, row)
            row = await run(ledger.video_operation, actor, request_id)
        await check_read()
        if await _identity(request) != actor:
            raise InferenceError(403, 'forbidden', '无权查看')
        return VideoStatus(request_id=str(request_id), phase=row['phase'], actual=row['actual'],
                           max_credits=row['maximum'], url=url if row['phase'] == 'confirmed' else None)

    return router
