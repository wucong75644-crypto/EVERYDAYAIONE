"""XL-01 phone login. Factory only: do not mount without approved providers and quotas."""
import hashlib
import secrets
from typing import Literal

from fastapi import APIRouter, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from psycopg import Error as DatabaseError
from starlette.concurrency import run_in_threadpool

from services.desktop_identity import IdentityDenied, IdentityUnavailable
from services.desktop_sessions import AccessExpired, Denied, Forbidden


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', str_max_length=512)


class Start(Input):
    client_id: str
    platform: str
    org_id: str
    method: Literal['sms', 'password', 'wecom_qr', 'wecom_browser'] = 'wecom_qr'
    redirect_uri: str | None = None
    client_state: str
    code_challenge: str
    code_challenge_method: str


class Attempt(Input):
    attempt_id: str
    attempt_secret: str


class Phone(Attempt):
    phone: str = Field(pattern=r'^1[3-9][0-9]{9}$')


class Sms(Phone):
    code: str = Field(pattern=r'^[0-9]{4,6}$')


class Password(Phone):
    password: str = Field(min_length=6, max_length=32)


class Exchange(Input):
    client_id: str
    attempt_id: str | None = None
    redirect_uri: str | None = None
    code: str
    code_verifier: str


class Refresh(Input):
    refresh_token: str


class Limited(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


class RedisDesktopLimit:
    """Fixed windows shared by workers. Never infer an address from client headers."""
    _HIT = """
    local retry = 0
    for _, key in ipairs(KEYS) do
        local count = redis.call('INCR', key)
        if count == 1 then redis.call('EXPIRE', key, ARGV[1]) end
        if count > tonumber(ARGV[2]) then
            retry = math.max(retry, redis.call('TTL', key), 1)
        end
    end
    return retry
    """

    _SHARED_HIT = """
    -- Check both windows before incrementing either. One blocked employee
    -- must not consume the remaining shared office IP allowance.
    local retry = 0
    for i, key in ipairs(KEYS) do
        local count = tonumber(redis.call('GET', key) or '0')
        if count >= tonumber(ARGV[i+1]) then
            retry = math.max(retry, math.ceil(redis.call('PTTL', key)/1000), 1)
        end
    end
    if retry > 0 then return retry end
    for _, key in ipairs(KEYS) do
        if redis.call('INCR', key) == 1 then redis.call('EXPIRE', key, ARGV[1]) end
    end
    return 0
    """

    def __init__(self, redis, quotas, *, window=60):
        if type(window) is not int or window < 1 or any(
            type(n) is not int or n < 1 for n in quotas.values()
        ):
            raise ValueError("Invalid desktop quota")
        self.redis, self.quotas, self.window = redis, dict(quotas), window

    def __call__(self, request, action, subject):
        if (action in ('/api/v1/images/generations', '/api/v1/images/edits')
                and 'image_async' in self.quotas
                and request.headers.get('prefer', '').strip().lower() == 'respond-async'):
            action = 'image_async'
        values = [('ip', request.client.host if request.client else 'unknown')]
        if subject:
            values.append(('subject', subject))
        keys = [
            f"xl:desktop:limit:{action}:{kind}:{hashlib.sha256(value.encode()).hexdigest()}"
            for kind, value in values
        ]
        if action + ':ip' in self.quotas:
            limits = [self.quotas[action]] * len(keys)
            limits[0] = self.quotas[action + ':ip']
            seconds = self.redis.eval(self._SHARED_HIT, len(keys), *keys, self.window, *limits)
        else:
            seconds = self.redis.eval(self._HIT, len(keys), *keys, self.window, self.quotas[action])
        if seconds:
            raise Limited(seconds)


class DesktopRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request):
            rid = secrets.token_hex(16)
            headers = {'X-Request-Id': rid, 'Cache-Control': 'no-store'}

            # The phase and endpoint are server constants. Never include request data,
            # SQL text, Redis command arguments or the exception message.
            request.state.login_stage = 'request'
            request.state.login_id = rid

            def error(status, code, message, kind='rejected'):
                logger.warning('Desktop auth | request_id={} endpoint={} stage={} status={} kind={}',
                               rid, self.name, request.state.login_stage, status, kind)
                return JSONResponse({'error': dict(type='authentication_error', code=code,
                                                    message=message, param=None),
                                     'request_id': rid}, status_code=status, headers=headers)
            try:
                response = await handle(request)
            except RequestValidationError:
                return error(400, 'invalid_request', '请求字段不合法')
            except Limited as exc:
                headers['Retry-After'] = str(exc.seconds)
                return error(429, 'rate_limited', '请稍后再试')
            except IdentityUnavailable:
                return error(503, 'service_unavailable', '余额暂不可用')
            except AccessExpired:
                return error(401, 'token_expired', '请刷新凭据')
            except Forbidden:
                return error(403, 'org_forbidden', '当前组织不可用')
            except (IdentityDenied, Denied):
                if self.name in ('bootstrap', 'logout', 'refresh'):
                    return error(401, 'session_revoked', '请重新登录')
                return error(400, 'invalid_grant', '登录验证失败')
            except Exception as exc:
                kind = 'redis' if isinstance(exc, RedisError) else (
                    'database' if isinstance(exc, DatabaseError) else 'internal'
                )
                return error(503, 'service_unavailable', '服务暂不可用', kind)
            response.headers.update(headers)
            return response
        return guarded


def _bearer(value):
    scheme, _, token = value.partition(' ')
    if scheme.lower() != 'bearer' or not token:
        raise Denied()
    return token


def phone_router(*, sessions, identity, sms, enforce_limit, wecom=None, model_catalog=None):
    """All dependencies mandatory. enforce_limit(request, action, subject) raises Limited."""
    router = APIRouter(prefix='/api/desktop', route_class=DesktopRoute)

    @router.post('/auth/start')
    def start(body: Start, request: Request):
        enforce_limit(request, 'start', body.org_id)
        if body.method.startswith('wecom_'):
            if wecom is None:
                raise Forbidden()
            return wecom.start(**body.model_dump())
        return sessions.start(**body.model_dump())

    @router.post('/auth/result')
    def result(body: Attempt, request: Request):
        enforce_limit(request, 'result', body.attempt_id)
        request.state.login_stage = 'grant'
        return sessions.result(body.attempt_id, body.attempt_secret)

    @router.get('/auth/qr', include_in_schema=False)
    def qr(request: Request, ticket: str):
        enforce_limit(request, 'qr', None)
        if wecom is None:
            raise Forbidden()
        return wecom.page(ticket)

    @router.post('/auth/cancel')
    def cancel(body: Attempt, request: Request):
        enforce_limit(request, 'cancel', body.attempt_id)
        sessions.cancel(body.attempt_id, body.attempt_secret)
        return {'status': 'cancelled'}

    def check(body, request, method, action):
        request.state.login_stage = 'limit'
        enforce_limit(request, action, body.phone)
        request.state.login_stage = 'attempt'
        return sessions.pending_org(body.attempt_id, body.attempt_secret, method)

    @router.post('/auth/send-code')
    async def send(body: Phone, request: Request):
        await run_in_threadpool(check, body, request, 'sms', 'send')
        request.state.login_stage = 'sms_send'
        if not await sms.send_verification_code(body.phone, 'login', desktop=True):
            raise RuntimeError('SMS unavailable')
        return {'message': '验证码已发送'}

    def issue(request, body, method, org, user):
        request.state.login_stage = 'authorize'
        sessions.verified(body.attempt_id, method=method, org_id=org, user_id=user)
        request.state.login_stage = 'grant'
        return sessions.result(body.attempt_id, body.attempt_secret)

    @router.post('/auth/login/phone')
    async def login_phone(body: Sms, request: Request):
        org = await run_in_threadpool(check, body, request, 'sms', 'verify')
        request.state.login_stage = 'sms_verify'
        if not await sms.verify_code(body.phone, body.code, 'login', desktop=True,
                                     request_id=request.state.login_id):
            raise Denied()
        request.state.login_stage = 'membership'
        try:
            user = await run_in_threadpool(identity.phone_user, org, body.phone)
        except IdentityDenied:
            # Unlike a password failure the phone has already been verified.
            raise Forbidden() from None
        return await run_in_threadpool(issue, request, body, 'sms', org, user)

    @router.post('/auth/login/password')
    def login_password(body: Password, request: Request):
        org = check(body, request, 'password', 'verify')
        request.state.login_stage = 'membership'

        def password_check():
            request.state.login_stage = 'password_check'

        user = identity.authenticate(org, body.phone, body.password, on_password_check=password_check)
        return issue(request, body, 'password', org, user)

    @router.post('/auth/exchange')
    def exchange(body: Exchange, request: Request):
        enforce_limit(request, 'exchange', body.attempt_id)
        request.state.login_stage = 'exchange'
        return sessions.exchange(**body.model_dump())

    @router.post('/auth/refresh')
    def refresh(body: Refresh, request: Request):
        enforce_limit(request, 'refresh', None)
        return sessions.refresh(body.refresh_token)

    @router.post('/auth/logout')
    def logout(request: Request, body: Refresh, authorization: str = Header(''), x_org_id: str = Header('')):
        enforce_limit(request, 'logout', None)
        sessions.logout(_bearer(authorization), body.refresh_token, x_org_id)
        return {'message': '已退出登录'}

    @router.get('/bootstrap')
    def bootstrap(request: Request, authorization: str = Header(''), x_org_id: str = Header('')):
        enforce_limit(request, 'bootstrap', None)
        user = sessions.access(_bearer(authorization), x_org_id)
        data = identity.bootstrap(x_org_id, user)
        if model_catalog is not None:
            catalog = model_catalog(x_org_id, user)
            data['default_model'] = catalog['default_model']
            data['capabilities'] = catalog['capabilities']
        return data

    return router
