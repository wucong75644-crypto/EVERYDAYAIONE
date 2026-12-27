"""Company image aliases only. No workspace upload, website conversation or Agent."""

import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from services.desktop_images import (
    MAX_BODY, MAX_FILES, MAX_REFERENCE, checked_image, quote_image,
)
from services.desktop_inference import InferenceError, InferenceRoute, authorize, reserve


class Parameters(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    model: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=20000)
    n: int = Field(default=1, ge=1, le=1)
    size: Literal['auto', '1024x1024'] = 'auto'
    response_format: Literal['b64_json'] = 'b64_json'


class ImageOutput(BaseModel):
    b64_json: str


class ImageResponse(BaseModel):
    created: int
    data: list[ImageOutput]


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


def image_router(*, catalog, provider):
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

        return await provider.generate(op, settings, params.prompt, refs, reauthorize)

    @router.post('/generations', response_model=ImageResponse, openapi_extra=_body(False))
    async def generations(request: Request):
        return await process(request, False)

    @router.post('/edits', response_model=ImageResponse, openapi_extra=_body(True))
    async def edits(request: Request):
        return await process(request, True)

    return router
