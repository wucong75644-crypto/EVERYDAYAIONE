"""Desktop workspace uses the same desktop session and request error envelope."""
import re
from datetime import datetime
from threading import BoundedSemaphore
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from services.desktop_workspace_download import CHUNK, read_chunk
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from services.desktop_images import low_memory
from services.desktop_inference import InferenceError, InferenceRoute, _header, authorize

BASE = '/api/desktop/workspace'
WORKSPACE_QUOTAS = {
    BASE + '/list': 120, BASE + '/search': 60, BASE + '/resolve': 120,
    BASE + '/assets': 120, BASE + '/upload': 30,
    BASE + '/assets/{asset_id}/thumbnail': 240, BASE + '/assets/{asset_id}/content': 240,
}


class WorkspaceItem(BaseModel):
    asset_id: UUID
    name: str
    kind: Literal['image', 'video']
    mime_type: str | None
    size: int | None
    sha256: str | None
    created_at: datetime


class WorkspacePage(BaseModel):
    data: list[WorkspaceItem]
    has_more: bool


def _range(header, size):
    if header is None:
        return 0, size
    match = re.fullmatch(r'bytes=([0-9]{0,19})-([0-9]{0,19})', header)
    if match:
        first, last = match.groups()
        if first or last:
            start = int(first) if first else max(0, size - int(last))
            end = min(size, int(last) + 1) if first and last else size
            if start < end:
                return start, end
    return None


def _content(file, size, mime, header):
    bounds = _range(header, size)
    if bounds is None:
        file.close()
        return Response(status_code=416, headers={'Content-Range': f'bytes */{size}'})
    start, end = bounds

    def chunks():
        with file:
            file.seek(start)
            remaining = end - start
            while remaining:
                chunk = file.read(min(remaining, 256 << 10))
                if not chunk:
                    raise OSError('Workspace read incomplete')
                remaining -= len(chunk)
                yield chunk

    headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(end - start),
               'X-Content-Type-Options': 'nosniff'}
    if header is not None:
        headers['Content-Range'] = f'bytes {start}-{end-1}/{size}'
    return StreamingResponse(chunks(), media_type=mime, headers=headers,
                             status_code=206 if header is not None else 200)


class Asset(BaseModel):
    asset_id: UUID
    name: str
    size: int
    mime: str
    sha256: str = Field(pattern='^[a-f0-9]{64}$')
    source: Literal['upload', 'generated']
    thumbnail: str | None = None


class Resolution(BaseModel):
    asset: Asset | None


class Uploaded(BaseModel):
    asset: Asset


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    sha256: str = Field(pattern='^[a-f0-9]{64}$')
    size: int = Field(gt=0, le=32_000_000)
    target_dir: str | None = Field(None, min_length=1, max_length=1024)
    name: str | None = Field(None, min_length=1, max_length=255)


class Entry(BaseModel):
    name: str
    is_dir: bool
    asset_id: UUID | None = None
    mime_type: str | None = None
    size: int | None = None
    sha256: str | None = None
    source: Literal['upload', 'generated'] | None = None
    workspace_path: str | None = None
    thumbnail: str | None = None


class Directory(BaseModel):
    path: str
    items: list[Entry]
    next_cursor: str | None


class Chunk(BaseModel):
    asset_id: UUID
    offset: int
    data: str


_UPLOAD = {'requestBody': {'required': True, 'content': {'multipart/form-data': {'schema': {
    'type': 'object', 'required': ['file'], 'additionalProperties': False,
    'oneOf': [{'required': ['sha256']}, {'maxProperties': 1}],
    'description': '新版须附 sha256。仅旧版 file 单字段上传要求 Idempotency-Key。',
    'properties': {'file': {'type': 'string', 'format': 'binary'},
                   'sha256': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
                   'target_dir': {'type': 'string', 'maxLength': 1024}},
}}}}}
_UPLOAD_SLOTS = BoundedSemaphore(3)
_DOWNLOAD_SLOTS = BoundedSemaphore(4)


class WorkspaceRoute(InferenceRoute):
    async def handle(self, scope, receive, send):
        try:
            await super().handle(scope, receive, send)
        finally:
            held = scope.pop('desktop.transfer', None)
            if held:
                held.release()

    async def before_body(self, request, length):
        if self.path != BASE + '/upload':
            return
        if length > 32_000_000 + (128 << 10):
            raise InferenceError(413, 'file_too_large', '上传请求过大')
        if _header(request, 'content-type').partition(';')[0].strip().lower() != 'multipart/form-data':
            raise InferenceError(400, 'invalid_request', '请使用 multipart/form-data')
        await _admit(request, _UPLOAD_SLOTS)


async def _admit(request, slots):
    if await run_in_threadpool(low_memory) or not slots.acquire(blocking=False):
        raise InferenceError(503, 'media_capacity', '素材处理繁忙，请稍后重试')
    request.scope['desktop.transfer'] = slots


def workspace_router(workspace):
    router = APIRouter(prefix=BASE, route_class=WorkspaceRoute)

    @router.get('/list', response_model=Directory, response_model_exclude_unset=True)
    async def listing(request: Request, path: str = Query('.', min_length=1, max_length=1024),
                      limit: int = Query(24, ge=1, le=100),
                      cursor: str | None = Query(None, pattern='^[A-Za-z0-9_-]{1,128}$')):
        from services.desktop_workspace_browse import browse
        return await browse(workspace, await authorize(request), path=path, q=None, limit=limit, cursor=cursor)

    @router.get('/search', response_model=Directory, response_model_exclude_unset=True)
    async def search(request: Request, q: str = Query(min_length=1, max_length=128),
                     path: str = Query('.', min_length=1, max_length=1024), limit: int = Query(24, ge=1, le=100),
                     cursor: str | None = Query(None, pattern='^[A-Za-z0-9_-]{1,128}$')):
        from services.desktop_workspace_browse import browse
        return await browse(workspace, await authorize(request), path=path, q=q, limit=limit, cursor=cursor)

    @router.post('/resolve', response_model=Resolution, response_model_exclude_unset=True)
    async def resolve_asset(request: Request, body: ResolveRequest):
        from services.desktop_workspace_upload import resolve
        if (body.target_dir is None) != (body.name is None):
            raise InferenceError(400, 'invalid_request', '指定目录和文件名必须同时提供')
        return {'asset': await resolve(workspace, await authorize(request), **body.model_dump())}

    @router.get('/assets', response_model=WorkspacePage)
    async def assets(request: Request, q: str = Query('', max_length=128),
                     sha256: str | None = Query(None, pattern='^[0-9a-f]{64}$'),
                     kind: Literal['image', 'video'] | None = None,
                     limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
        if '\0' in q:
            raise InferenceError(400, 'invalid_request', '关键词无效')
        return await workspace.list_assets(await authorize(request), q, sha256, kind, limit, offset)

    @router.post('/upload', response_model=Uploaded | WorkspaceItem, response_model_exclude_unset=True,
                 openapi_extra=_UPLOAD)
    async def upload(request: Request):
        async with request.form(max_files=1, max_fields=2) as form:
            file = form.get('file')
            if (not isinstance(file, UploadFile) or len(form) != len(form.multi_items())
                    or set(form) - {'file', 'sha256', 'target_dir'}):
                raise InferenceError(400, 'invalid_request', '请检查文件与表单字段')
            actor = await authorize(request)
            key = _header(request, 'idempotency-key')
            if set(form) == {'file'} and key:
                return await workspace.upload(actor, key, file)
            digest, target = form.get('sha256', ''), form.get('target_dir')
            if not re.fullmatch('[0-9a-f]{64}', digest) or (target is not None and not 1 <= len(target) <= 1024):
                raise InferenceError(400, 'invalid_request', '请检查摘要和目标目录')
            from services.desktop_workspace_upload import upload as store
            return {'asset': await store(workspace, actor, file, digest, target)}

    @router.get('/assets/{asset_id}/thumbnail', response_class=Response,
                responses={200: {'content': {'image/jpeg': {}}}})
    async def thumbnail(request: Request, asset_id: UUID):
        await _admit(request, _DOWNLOAD_SLOTS)
        data = await workspace.preview(await authorize(request), asset_id)
        return Response(data, media_type='image/jpeg', headers={'X-Content-Type-Options': 'nosniff'})

    @router.get('/assets/{asset_id}/content', response_class=Response, responses={
        200: {'description': '原文件'}, 206: {'description': '单段字节范围'},
        416: {'description': '字节范围无效'},
    })
    async def content(request: Request, asset_id: UUID, offset: int | None = Query(None, ge=0),
                      limit: int | None = Query(None, ge=1, le=CHUNK)):
        await _admit(request, _DOWNLOAD_SLOTS)
        if offset is not None or limit is not None:
            if 'range' in request.headers:
                raise InferenceError(400, 'invalid_request', '分块参数和 Range 不可混用')
            data = await read_chunk(workspace, await authorize(request), asset_id, offset or 0, limit or CHUNK)
            return JSONResponse(Chunk(**data).model_dump(mode='json'))
        header = _header(request, 'range') if 'range' in request.headers else None
        file, size, mime = await workspace.open_content(await authorize(request), asset_id)
        return _content(file, size, mime, header)

    return router
