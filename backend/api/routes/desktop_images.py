"""Company image aliases with multipart or ordered workspace references."""

import asyncio
import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager
from io import BytesIO
from threading import BoundedSemaphore
from typing import Literal
from uuid import UUID

import anyio
from loguru import logger
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from services import desktop_workspace_inputs
from api.routes.desktop_auth import Limited, RedisDesktopLimit
from services.desktop_claims import ClaimLease
from services.desktop_sessions import Denied
from services.desktop_images import (
    MAX_BODY, MAX_FILES, MAX_REFERENCE, checked_image, low_memory as _low_memory, quote_image,
)
from services.desktop_inference import InferenceError, InferenceRoute, _header, _identity, authorize, reserve


class Parameters(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    model: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=20000)
    n: int = Field(default=1, ge=1, le=1)
    size: Literal['auto', '1024x1024'] = Field(
        default='auto', description='auto 为 1K 自动比例；1024x1024 为 1K 方图（1:1），不保证精确像素。服务端不裁切或缩放。',
    )
    response_format: Literal['b64_json'] = 'b64_json'


class WorkspaceEdit(Parameters):
    image_asset_ids: list[desktop_workspace_inputs.AssetId] = Field(min_length=1, max_length=MAX_FILES)


class ImageOutput(BaseModel):
    b64_json: str


class ImageResponse(BaseModel):
    """返回供应商原图，实际像素以解码结果为准。1024x1024 表示 1K 方图，不裁切或缩放。"""

    created: int
    data: list[ImageOutput]


def _image_response(content: bytes, created: int) -> Response:
    # Complete JSON before sending headers. Encode in multiples of 3 so only the
    # last chunk has padding, without retaining large base64 and Unicode copies.
    out = BytesIO()
    out.write(b'{"created":%d,"data":[{"b64_json":"' % created)
    source = memoryview(content)
    chunk = 48 * 1024
    for offset in range(0, len(source), chunk):
        out.write(base64.b64encode(source[offset:offset + chunk]))
    out.write(b'"}]}')
    return Response(out.getvalue(), media_type='application/json')


def _unique(items):
    fields = {}
    for name, value in items:
        if name in fields:
            raise ValueError('Repeated scalar')
        if name in ('mask', 'background'):
            raise InferenceError(400, 'unsupported_capability', '暂不支持蒙版或背景参数')
        fields[name] = value
    return fields


async def _parse(request, edit):
    media = request.headers.get('content-type', '').partition(';')[0].strip().lower()
    length = int(request.headers['content-length'])
    refs = []
    if media == 'application/json' and length <= 256_000:
        fields = json.loads(await request.body(), object_pairs_hook=_unique)
        params = (WorkspaceEdit if edit else Parameters).model_validate(fields)
    elif edit and media == 'multipart/form-data' and length <= MAX_BODY:
        async with request.form(max_files=MAX_FILES, max_fields=6) as form:
            fields = _unique((name, value) for name, value in form.multi_items() if name != 'image[]')
            if fields.get('n') == '1':
                fields['n'] = 1
            uploads = form.getlist('image[]')
            if not uploads:
                raise ValueError('Missing image')
            for part in uploads:
                if not isinstance(part, UploadFile) or not part.size or part.size > MAX_REFERENCE:
                    raise ValueError('Invalid file')
                refs.append(await run_in_threadpool(
                    checked_image, await part.read(MAX_REFERENCE + 1), part.content_type, MAX_REFERENCE,
                ))
        params = Parameters.model_validate(fields)
    else:
        raise ValueError('Invalid request size or type')
    if not params.prompt.strip():
        raise ValueError('Empty prompt')
    return params, refs


def _body(edit):
    schema = Parameters.model_json_schema()
    if edit:
        schema['properties']['image[]'] = {
            'type': 'array', 'minItems': 1, 'maxItems': MAX_FILES,
            'items': {'type': 'string', 'format': 'binary'},
        }
        schema['required'].append('image[]')
    media = 'multipart/form-data' if edit else 'application/json'
    content = {media: {'schema': schema}}
    if edit:
        content['application/json'] = {'schema': WorkspaceEdit.model_json_schema()}
    return {'requestBody': {'required': True, 'content': content}}


class _ImageRoute(InferenceRoute):
    """Keep the worker-independent lease through the final send, including disconnect."""
    async def handle(self, scope, receive, send):
        try:
            await super().handle(scope, receive, send)
            delivered = scope.pop('desktop.image_delivery', None)
            if delivered:
                ledger, actor, order = delivered
                try:
                    await run_in_threadpool(ledger.mark_image_delivered, actor, order)
                except Exception:
                    # A failed acknowledgement can only lead to another free claim.
                    logger.warning('Image delivery marker pending | request_id={}', order)
        finally:
            lease = scope.pop('desktop.claim', None)
            if lease:
                with anyio.CancelScope(shield=True):
                    try:
                        await run_in_threadpool(lease.release)
                    except Exception:
                        logger.warning('Image claim lease cleanup deferred until expiry')


def image_router(*, catalog, provider):
    slots = BoundedSemaphore(2)

    @asynccontextmanager
    async def capacity():
        if await run_in_threadpool(_low_memory) or not slots.acquire(blocking=False):
            raise InferenceError(503, 'image_capacity', '图片处理繁忙，请稍后再试')
        try:
            yield
        finally:
            slots.release()

    router = APIRouter(prefix='/api/v1/images', route_class=_ImageRoute)

    async def process(request, edit, queued):
        actor = await authorize(request)
        try:
            params, refs = await _parse(request, edit)
        except InferenceError:
            raise
        except Exception:
            raise InferenceError(400, 'invalid_request', '请检查图片、格式、尺寸和参数') from None
        if provider is None or (refs and provider.storage is None):
            raise InferenceError(503, 'service_unavailable', '图片服务暂不可用')
        args = (actor.org_id, actor.user_id, params.model, edit)
        model = await run_in_threadpool(catalog.image, *args)
        settings = quote_image(model, params.size, edit)
        # Signed locations never become part of the stable, ordered billing identity.
        asset_ids = params.image_asset_ids if isinstance(params, WorkspaceEdit) else []
        payload = params.model_dump()
        payload['references'] = [hashlib.sha256(item.content).hexdigest() for item in refs]
        if queued:
            # Only multipart references need staging. A waiting order must not own
            # an expiring workspace read grant or expose one in its billing identity.
            hashes = None
            if asset_ids:
                provider.validate_edit(settings, params.prompt, asset_ids)
                hashes = await desktop_workspace_inputs.validate_edit(request, actor, asset_ids)
                keys = []
            else:
                keys = await provider.stage(actor.request_id, settings, params.prompt, refs)
            refs.clear()
            try:
                order = await reserve(request, actor, params.model, model, payload,
                                      settings['total_credits'], enqueue_image=True, asset_sha256=hashes)
            except (InferenceError, Denied):
                # Known admission refusal. An ambiguous DB commit instead leaves
                # private refs for the worker or the bucket lifecycle to reclaim.
                if keys:
                    await provider.storage.cleanup(keys)
                raise
            # Report the durable receipt on retries, including later delivery errors.
            # Keep this attempt's identity unchanged for auth and upload cleanup.
            request.state.desktop_receipt_id = order['request_id']
            if keys and order['request_id'] != actor.request_id:
                # Idempotent replay: the first order's namespace is untouched.
                await provider.storage.cleanup(keys)
            return order

        urls = await desktop_workspace_inputs.resolve_edit(request, actor, asset_ids) if asset_ids else []
        op = await reserve(request, actor, params.model, model, payload, settings['total_credits'])

        async def reauthorize(*, before_submit=False):
            if before_submit and asset_ids:
                await desktop_workspace_inputs.recheck_assets(
                    request, actor, ((aid, 'image') for aid in dict.fromkeys(asset_ids)),
                )
            if await run_in_threadpool(catalog.image, *args) != model:
                raise InferenceError(403, 'model_forbidden', '图片模型已变更')

        # The iterator releases the list on exhaustion, before any provider wait.
        uploads = iter(refs)
        del refs
        image = await provider.generate(op, settings, params.prompt, uploads, reauthorize,
                                        workspace_urls=urls)
        return _image_response(image.content, int(time.time()))

    async def submit(request, edit):
        prefer = _header(request, 'prefer').strip().lower()
        if prefer and prefer != 'respond-async':
            raise InferenceError(400, 'invalid_request', '不支持的图片响应偏好')
        queued = getattr(request.app.state, 'desktop_image_queue', None) is not None
        if not queued:
            if prefer:
                raise InferenceError(400, 'unsupported_capability', '图片队列不可用')
            async with capacity():
                return await process(request, edit, False)

        if edit:
            async with capacity():
                order = await process(request, edit, True)
        else:
            # Small JSON only. No decoder/upload slot while inserting an order.
            if await run_in_threadpool(_low_memory):
                raise InferenceError(503, 'image_capacity', '图片处理繁忙，请稍后再试')
            order = await process(request, edit, True)
        if prefer:
            return JSONResponse(order, status_code=202 if order['actual'] is None else 200,
                                headers={'Preference-Applied': 'respond-async'})
        return await wait_original(request, order)

    async def wait_original(request, order):
        # Old clients wait for a receipt, never own the job. Disconnect and
        # timeout do not cancel it, release credit, or repeat the supplier call.
        actor = await authorize(request)
        ledger = request.app.state.desktop_inference.ledger
        original_id = order['request_id']
        deadline = time.monotonic() + provider.wait
        while order['actual'] is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise InferenceError(504, 'upstream_timeout', '图片请求超时，请按原请求号核对',
                                     request_id=original_id)
            await asyncio.sleep(min(provider.interval, remaining))
            if await _identity(request) != actor:
                raise InferenceError(403, 'org_forbidden', '无权查询该图片')
            order = await run_in_threadpool(ledger.status, actor, original_id)
        if order['phase'] != 'confirmed':
            raise InferenceError(502, 'upstream_error', '图片任务已结束，请核对原单',
                                 request_id=original_id)
        async with capacity():
            return await retrieve(original_id, request)

    @router.post('/generations', response_model=ImageResponse, openapi_extra=_body(False))
    async def generations(request: Request):
        return await submit(request, False)

    @router.post('/edits', response_model=ImageResponse, openapi_extra=_body(True))
    async def edits(request: Request):
        return await submit(request, True)

    @router.get('/{request_id}', response_model=ImageResponse)
    async def original(request_id: UUID, request: Request):
        async with capacity():
            return await retrieve(request_id, request)

    async def retrieve(request_id, request):
        actor = await authorize(request)
        ledger = request.app.state.desktop_inference.ledger
        row = await run_in_threadpool(ledger.image_result, actor, request_id)

        async def permitted():
            model = await run_in_threadpool(catalog.image, actor.org_id, actor.user_id,
                                            row['alias'], row['route'].endswith('/edits'))
            if model != row['model_id']:
                raise InferenceError(403, 'model_forbidden', '图片模型已变更')

        await permitted()
        if row['phase'] == 'refunded':
            raise InferenceError(409, 'image_refunded', '图片订单已退款')
        if row['phase'] != 'confirmed':
            raise InferenceError(409, 'image_not_ready', '图片尚未结算，请稍后查询原单')
        if provider is None or not row['provider_id']:
            raise InferenceError(503, 'service_unavailable', '图片服务暂不可用')
        limiter = request.app.state.desktop_inference.limit
        if isinstance(limiter, RedisDesktopLimit):
            lease = ClaimLease(limiter.redis, actor, provider.wait)
            request.scope['desktop.claim'] = lease
            if await run_in_threadpool(lease.acquire):
                # Concurrency is released by send completion, not a fixed quota window.
                raise Limited(1)
        image = await provider.retrieve(row['provider_id'], row['model_id'])
        await permitted()
        if await _identity(request) != actor:
            raise InferenceError(403, 'org_forbidden', '无权领取该图片')
        response = _image_response(image.content, int(row['created_at'].timestamp()))
        if getattr(request.app.state, 'desktop_image_queue', None) is not None:
            request.scope['desktop.image_delivery'] = (ledger, actor, request_id)
        return response

    return router
