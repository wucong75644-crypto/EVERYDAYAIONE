"""Company image aliases only. No workspace upload, website conversation or Agent."""

import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from services.desktop_images import (
    MAX_BODY, MAX_FILES, MAX_REFERENCE, checked_image, quote_image,
)
from services.desktop_inference import InferenceError, InferenceRoute, _identity, authorize, reserve


class Parameters(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    model: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=20000)
    n: int = Field(default=1, ge=1, le=1)
    size: Literal['auto', '1024x1024'] = Field(
        default='auto', description='auto 为 1K 自动比例；1024x1024 为 1K 方图（1:1），不保证精确像素。服务端不裁切或缩放。',
    )
    response_format: Literal['b64_json'] = 'b64_json'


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
    expected = 'multipart/form-data' if edit else 'application/json'
    if media != expected or int(request.headers['content-length']) > (MAX_BODY if edit else 256_000):
        raise ValueError('Invalid request size or type')
    refs = []
    if not edit:
        fields = json.loads(await request.body(), object_pairs_hook=_unique)
    else:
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
    return {'requestBody': {'required': True, 'content': {media: {'schema': schema}}}}


def _low_memory():
    # Allow headroom for two workers decoding 16 MP images, upload buffers and JSON.
    try:
        with Path('/proc/meminfo').open() as stats:
            for line in stats:
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) < 384 * 1024
    except (OSError, ValueError, IndexError):
        pass  # Systems without Linux memory stats still have the worker limit.
    return False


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

    router = APIRouter(prefix='/api/v1/images', route_class=InferenceRoute)

    async def process(request, edit):
        actor = await authorize(request)
        try:
            params, refs = await _parse(request, edit)
        except InferenceError:
            raise
        except Exception:
            raise InferenceError(400, 'invalid_request', '请检查图片、格式、尺寸和参数') from None
        if provider is None or (edit and provider.storage is None):
            raise InferenceError(503, 'service_unavailable', '图片服务暂不可用')
        args = (actor.org_id, actor.user_id, params.model, edit)
        model = await run_in_threadpool(catalog.image, *args)
        settings = quote_image(model, params.size, edit)
        payload = params.model_dump()
        payload['references'] = [hashlib.sha256(item.content).hexdigest() for item in refs]
        op = await reserve(request, actor, params.model, model, payload, settings['total_credits'])

        async def reauthorize():
            if await run_in_threadpool(catalog.image, *args) != model:
                raise InferenceError(403, 'model_forbidden', '图片模型已变更')

        # The iterator releases the list on exhaustion, before any provider wait.
        uploads = iter(refs)
        del refs
        image = await provider.generate(op, settings, params.prompt, uploads, reauthorize)
        return _image_response(image.content, int(time.time()))

    @router.post('/generations', response_model=ImageResponse, openapi_extra=_body(False))
    async def generations(request: Request):
        async with capacity():
            return await process(request, False)

    @router.post('/edits', response_model=ImageResponse, openapi_extra=_body(True))
    async def edits(request: Request):
        async with capacity():
            return await process(request, True)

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
        image = await provider.retrieve(row['provider_id'], row['model_id'])
        await permitted()
        if await _identity(request) != actor:
            raise InferenceError(403, 'org_forbidden', '无权领取该图片')
        return _image_response(image.content, int(row['created_at'].timestamp()))

    return router
