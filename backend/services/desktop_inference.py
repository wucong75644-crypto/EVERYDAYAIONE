"""Common desktop inference boundary. Caller supplies trusted server dependencies."""
import hashlib
import json
import re
from dataclasses import dataclass
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from api.routes.desktop_auth import Limited
from services.desktop_chat_limits import CHAT_BYTES
from services.desktop_sessions import AccessExpired, Denied, Forbidden


class InferenceError(Exception):
    def __init__(self, status, code, message, *, request_id=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.request_id = request_id


@dataclass(frozen=True)
class Principal:
    org_id: str
    user_id: str
    request_id: str


@dataclass(frozen=True)
class Dependencies:
    sessions: object
    ledger: object
    limit: object
    permits: object
    body_limit: int


def bind_inference(app, *, sessions, ledger, enforce_limit, permits=None, body_limit=64 << 20):
    app.state.desktop_inference = Dependencies(sessions, ledger, enforce_limit, permits, body_limit)


def _header(request, name):
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise InferenceError(400, 'invalid_request', '请求头重复')
    return values[0] if values else ''


async def _identity(request):
    deps = request.app.state.desktop_inference
    scheme, _, token = _header(request, 'authorization').partition(' ')
    if scheme.lower() != 'bearer' or not token:
        raise Denied()
    org = _header(request, 'x-org-id')
    if not org:
        raise Forbidden()
    user = await run_in_threadpool(deps.sessions.access, token, org)
    return Principal(org, user, request.state.desktop_id)


async def authorize(request):
    if not hasattr(request.state, 'desktop_actor'):
        actor = await _identity(request)
        limit = request.app.state.desktop_inference.limit
        await run_in_threadpool(limit, request, request.scope['route'].path, actor.user_id)
        request.state.desktop_actor = actor
    return request.state.desktop_actor


class InferenceRoute(APIRoute):
    async def before_body(self, request, length):
        """Optional admission check after authentication, before JSON parsing."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request: Request):
            request.state.desktop_id = str(uuid4())
            headers = {'Cache-Control': 'no-store'}

            def response_id():
                return getattr(request.state, 'desktop_receipt_id', request.state.desktop_id)

            def error(status, code, message, request_id=None):
                headers['X-Request-Id'] = request_id or response_id()
                kind = {400: 'invalid_request_error', 401: 'authentication_error',
                        402: 'billing_error', 403: 'permission_error',
                        409: 'conflict_error', 429: 'rate_limit_error'}.get(status, 'server_error')
                return JSONResponse({'error': dict(message=message, code=code, type=kind, param=None),
                                     'request_id': headers['X-Request-Id']},
                                    status_code=status, headers=headers)
            try:
                await authorize(request)
                if (request.method == 'POST'
                        and self.path in ('/api/desktop/requests/{request_id}/cancel',
                                          '/api/desktop/ws-ticket')):
                    if _header(request, 'content-length') not in ('', '0'):
                        return error(400, 'invalid_request', '该请求不接受请求体')
                    async for chunk in request.stream():
                        if chunk:
                            return error(400, 'invalid_request', '该请求不接受请求体')
                elif request.method == 'POST':
                    batch = self.path in ('/api/desktop/images/status', '/api/desktop/workspace/resolve')
                    upload = self.path == '/api/desktop/workspace/upload'
                    key = _header(request, 'idempotency-key')
                    if not batch and (key or not upload) and not re.fullmatch(r'[!-~]{1,128}', key):
                        return error(400, 'invalid_request', '请提供有效幂等键')
                    task = _header(request, 'x-task-id')
                    if task and not re.fullmatch(r'[!-~]{1,128}', task):
                        return error(400, 'invalid_request', '任务编号无效')
                    limit = request.app.state.desktop_inference.body_limit
                    if batch or request.url.path.endswith('/chat/completions'):
                        if _header(request, 'content-type').partition(';')[0].strip().lower() != 'application/json':
                            return error(400, 'invalid_request', '请使用 JSON')
                        limit = min(limit, 4096 if batch else CHAT_BYTES)
                    if '/videos/' in request.url.path:
                        if _header(request, 'content-type').partition(';')[0].strip().lower() != 'application/json':
                            return error(400, 'invalid_request', '请使用 JSON')
                        limit = min(limit, 48 << 20)
                    length = _header(request, 'content-length')
                    if not length.isascii() or not length.isdigit() or int(length) > limit:
                        return error(400, 'invalid_request', '请提供限制内的请求长度')
                    receive = request.receive
                    remaining = int(length)

                    async def bounded():
                        nonlocal remaining
                        message = await receive()
                        remaining -= len(message.get('body', b''))
                        if remaining < 0:
                            raise HTTPException(400)
                        return message
                    request = Request(request.scope, bounded)
                    await self.before_body(request, remaining)
                response = await handle(request)
            except InferenceError as exc:
                if exc.code == "media_capacity" and self.path == "/api/v1/chat/completions":
                    headers["Retry-After"] = "3"
                return error(exc.status, exc.code, exc.message, exc.request_id)
            except AccessExpired:
                return error(401, 'token_expired', '请刷新凭据')
            except Forbidden:
                return error(403, 'org_forbidden', '当前组织不可用')
            except Denied:
                return error(401, 'session_revoked', '请重新登录')
            except Limited as exc:
                headers['Retry-After'] = str(exc.seconds)
                return error(429, 'rate_limited', '请稍后再试')
            except (RequestValidationError, HTTPException, json.JSONDecodeError):
                return error(400, 'invalid_request', '请求格式错误')
            except Exception:
                return error(503, 'service_unavailable', '服务暂不可用')
            headers['X-Request-Id'] = response_id()
            response.headers.update(headers)
            return response
        return guarded


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _chat_digest(alias, payload):
    """Same canonical JSON fingerprint without joining an expanded chat twice."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                               separators=(',', ':'), allow_nan=False)
    for piece in encoder.iterencode([alias, payload]):
        for start in range(0, len(piece), 65536):
            digest.update(piece[start:start + 65536].encode())
    return digest.hexdigest()


async def reserve(request, principal, alias, model_id, payload, maximum, *, enqueue_image=False,
                  asset_sha256=None):
    deps = request.app.state.desktop_inference
    key = _header(request, 'idempotency-key')
    task = _header(request, 'x-task-id')
    if request.scope.get('desktop.chat_bytes'):
        fingerprint = await run_in_threadpool(_chat_digest, alias, payload)
    else:
        fingerprint = _hash(json.dumps([alias, payload], ensure_ascii=False, sort_keys=True,
                                       separators=(',', ':'), allow_nan=False))
    op = Operation(deps.ledger, principal, request, model_id)
    await op.check()
    args = (principal, request.url.path, _hash(key), fingerprint,
            alias, model_id, maximum, _hash(task) if task else None)
    if enqueue_image:
        # The order owns this immutable server snapshot. Keep the idempotency
        # key tied to the client's ordered asset IDs, not later file changes.
        if asset_sha256 is not None:
            payload = dict(payload, asset_sha256=asset_sha256)
        return await run_in_threadpool(deps.ledger.enqueue_image, *args, payload)
    await run_in_threadpool(deps.ledger.reserve, *args)
    return op


class Operation:
    def __init__(self, ledger, principal, request=None, model_id=None):
        self.ledger, self.actor = ledger, principal
        self.request_id = principal.request_id
        self.request, self.model_id = request, model_id

    async def check(self):
        permits = self.request.app.state.desktop_inference.permits
        if await _identity(self.request) != self.actor:
            raise Forbidden()
        if permits is not None and await run_in_threadpool(
                permits, self.actor.org_id, self.actor.user_id, self.model_id) is not True:
            raise InferenceError(403, 'model_forbidden', '模型未授权')

    async def dispatch(self):
        try:
            await self.check()
        except Exception:
            await self.failed()
            raise
        await run_in_threadpool(self.ledger.dispatch, self.actor)

    async def accepted(self, provider_id):
        await run_in_threadpool(self.ledger.accepted, self.actor, provider_id)

    async def finish(self, actual, usage):
        await run_in_threadpool(self.ledger.finish, self.actor, actual, usage)

    async def failed(self):
        await run_in_threadpool(self.ledger.failed, self.actor)

    async def uncertain(self):
        await run_in_threadpool(self.ledger.uncertain, self.actor)
