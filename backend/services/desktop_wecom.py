"""Company-hosted WeCom login. No website session or default enterprise credentials."""
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode, urlsplit

from loguru import logger
from psycopg import Error as DatabaseError
from redis.exceptions import RedisError

from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from core.db_scope import DatabaseAccessKind, DatabaseScope, _scoped_cursor
from core.desktop_privacy import QR_PARENTS, QR_SITE, QR_SUCCESS_POLICY
from core.exceptions import ExternalServiceError, PermissionDeniedError
from services.desktop_sessions import Denied, Forbidden
from services.org.config_resolver import OrgConfigResolver


class Admission(Protocol):
    def provision_if_eligible(self, *, org_id: str, corp_id: str, userid: str,
                              attempt_id: str) -> str:
        """Atomically recheck live eligibility, removal history and attempt before creation.

        An implementation must persist the authoritative mapping and membership,
        and return the internal user ID. Never restore a removed member.
        """
        ...


class DesktopAdmission:
    """Run only as the trusted service role against the reviewed 399 migration."""

    def __init__(self, db):
        self.db = db

    def provision_if_eligible(self, *, org_id, corp_id, userid, attempt_id):
        scope = DatabaseScope(None, org_id, DatabaseAccessKind.AUTHORIZATION)
        with _scoped_cursor(self.db.pool, scope) as cur:
            cur.execute("SELECT public.desktop_admit_wecom(%s,%s,%s,%s) AS uid",
                        (org_id, corp_id, userid, hashlib.sha256(attempt_id.encode()).hexdigest()))
            result = cur.fetchone()['uid']
        if not result:
            raise Forbidden()
        return str(result)


def _origin(value):
    if not re.fullmatch(r'(?:https://[A-Za-z0-9.-]+|http://127\.0\.0\.1)(?::[1-9][0-9]{0,4})?', value):
        raise ValueError('Invalid desktop origin')
    urlsplit(value).port  # Validate port range.
    return value


# WwLogin starts at open.work and can navigate to login.work.
_QR_ORIGINS = ('https://open.work.weixin.qq.com', 'https://login.work.weixin.qq.com')


@dataclass
class _CallbackTrace:
    """Per request only. Never store provider data, state or principal here."""

    stage: str = 'state'

    def identity_lookup(self):
        self.stage = 'provider_identity'

    def failure(self, exc):
        if isinstance(exc, RedisError):
            return 'redis', 'wecom_service_unavailable'
        if isinstance(exc, DatabaseError):
            if exc.sqlstate == '55P03' and self.stage.startswith('admission_'):
                return 'database', 'wecom_admission_busy'
            return 'database', 'wecom_service_unavailable'
        if isinstance(exc, ExternalServiceError):
            return 'provider', 'wecom_exchange_failed'
        if isinstance(exc, (PermissionDeniedError, Denied)):
            return 'rejected', {
                'state': 'wecom_state_invalid',
                'attempt': 'wecom_attempt_invalid',
                'configuration': 'wecom_configuration_unavailable',
                'provider_identity': 'wecom_identity_unavailable',
                'mapping': 'wecom_admission_denied',
                'admission_mapped': 'wecom_admission_denied',
                'admission_unmapped': 'wecom_admission_denied',
                'admission_ambiguous': 'wecom_admission_denied',
                'verification': 'wecom_verification_failed',
                'grant': 'wecom_grant_failed',
            }.get(self.stage, 'wecom_service_unavailable')
        return 'internal', 'wecom_service_unavailable'


class DesktopWecom:
    def __init__(self, sessions, oauth, *, public_origin, frame_origins, admission: Admission | None = None):
        self.sessions = sessions
        self.redis = sessions.redis
        self.oauth = oauth
        self.origin = _origin(public_origin)
        if not self.origin.startswith('https://'):
            raise ValueError('Company login requires HTTPS')
        self.frames = ' '.join(_origin(x) for x in frame_origins)
        if not self.frames:
            raise ValueError('Missing desktop frame origins')
        self.admission = admission

    def _credentials(self, org):
        rows = (self.oauth.db.table('organizations').select('wecom_corp_id, status')
                .eq('id', org).limit(2).execute().data)
        if not rows or len(rows) != 1 or rows[0]['status'] != 'active':
            raise Forbidden()
        resolver = OrgConfigResolver(self.oauth.db)
        corp = rows[0].get('wecom_corp_id')
        agent = resolver.get(org, 'wecom_agent_id')
        secret = resolver.get(org, 'wecom_agent_secret')
        redirect = self.oauth.settings.wecom_oauth_redirect_uri
        if not (corp and agent and secret and redirect == self.origin + '/api/auth/wecom/callback'):
            raise Forbidden()
        fingerprint = hashlib.sha256(json.dumps([corp, agent, secret, redirect]).encode()).hexdigest()
        return corp, agent, secret, fingerprint

    def _store(self, kind, data):
        ticket = secrets.token_urlsafe(32)
        if not self.redis.set(f'xl:desktop:{kind}:{ticket}', json.dumps(data),
                              ex=self.sessions.ATTEMPT_SECONDS, nx=True):
            raise Denied()
        return ticket

    def _take(self, kind, ticket, trace=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket):
            raise Denied()
        raw = self.redis.getdel(f'xl:desktop:{kind}:{ticket}')
        if not raw:
            raise Denied()
        data = json.loads(raw)
        if trace is not None:
            trace.stage = 'attempt'
        self.sessions.check_pending(data['aid'], data['method'], data['org'])
        return data

    def start(self, **params):
        org, method = params['org_id'], params['method']
        if org not in self.sessions.enabled_orgs or method not in ('wecom_qr', 'wecom_browser'):
            raise Forbidden()
        *_, fingerprint = self._credentials(org)
        result = self.sessions.start(**params)
        ticket = self._store('page', dict(aid=result['attempt_id'], org=org,
                                          method=method, fingerprint=fingerprint))
        field = 'authorization_url' if method == 'wecom_browser' else 'qr_page_url'
        result[field] = self.origin + '/api/desktop/auth/qr?ticket=' + ticket
        return result

    def _current(self, data):
        corp, agent, secret, fingerprint = self._credentials(data['org'])
        if not secrets.compare_digest(data['fingerprint'], fingerprint):
            raise Forbidden()
        return corp, agent, secret

    def _company_qr(self, data):
        return data['method'] == 'wecom_qr' and self.origin == self.frames == QR_SITE

    def page(self, ticket):
        data = self._take('page', ticket)
        corp, agent, _ = self._current(data)
        state = 'xl.' + self._store('oauth', data)
        params = self.oauth.build_qr_url(state, corp_id=corp, agent_id=agent)
        # Escaped JSON and a per-response nonce. No postMessage can approve login.
        config = json.dumps(dict(id='qr', appid=corp, agentid=agent,
                                 redirect_uri=params['redirect_uri'], state=state, lang='zh')).replace('<', r'\u003c')
        nonce = secrets.token_urlsafe(24)
        parents = QR_PARENTS if self._company_qr(data) else self.frames
        csp = ("default-src 'none'; base-uri 'none'; form-action 'none'; "
               f"frame-ancestors {parents}; script-src 'nonce-{nonce}'; "
               f"frame-src {' '.join(_QR_ORIGINS)}; style-src 'unsafe-inline'")
        return HTMLResponse(
            '<!doctype html><html lang="zh"><meta charset="UTF-8"><title>企业微信登录</title>'
            '<div id="qr"></div>'
            f'<script nonce="{nonce}">window.addEventListener("message",e=>{{'
            'const frame=document.querySelector("#qr iframe");'
            f'if(!frame||e.source!==frame.contentWindow||!{json.dumps(_QR_ORIGINS)}.includes(e.origin))'
            'e.stopImmediatePropagation();},true);</script>'
            f'<script nonce="{nonce}" src="https://wwcdn.weixin.qq.com/node/wework/wwopen/js/wwLogin-1.2.7.js"></script>'
            f'<script nonce="{nonce}">const config={config};'
            'config.redirect_uri=encodeURIComponent(config.redirect_uri);'
            'new window.WwLogin(config);</script></html>',
            headers={'Content-Security-Policy': csp, 'Cache-Control': 'no-store',
                     'Referrer-Policy': 'no-referrer'},
        )

    def _finish(self, data, corp, userid, trace):
        org, aid, method = data['org'], data['aid'], data['method']
        trace.stage = 'attempt'
        self.sessions.check_pending(aid, method, org)
        trace.stage = 'configuration'
        self._current(data)
        trace.stage = 'mapping'
        mappings = (self.oauth.db.table('wecom_user_mappings').select('user_id')
                    .eq('corp_id', corp).eq('wecom_userid', userid).limit(2).execute().data)
        if self.admission is not None:
            # The pre-read is diagnostic only. The locked function decides eligibility.
            trace.stage = ('admission_unmapped' if not mappings else
                           'admission_mapped' if len(mappings) == 1 else 'admission_ambiguous')
            user = self.admission.provision_if_eligible(
                org_id=org, corp_id=corp, userid=userid, attempt_id=aid,
            )
        elif mappings and len(mappings) == 1:
            user = mappings[0]['user_id']
        else:
            raise Forbidden()
        if not user:
            raise Forbidden()
        trace.stage = 'verification'
        self.sessions.verified(aid, method=method, org_id=org, user_id=str(user))
        if method == 'wecom_browser':
            trace.stage = 'grant'
            uri, grant = self.sessions.browser_grant(aid)
            return RedirectResponse(uri + '?' + urlencode({'code': grant['code'], 'state': grant['state']}), 302)
        headers = {'Content-Security-Policy': QR_SUCCESS_POLICY} if self._company_qr(data) else {}
        return HTMLResponse('授权成功，请返回小蓝。', headers=headers)

    async def callback(self, state, code, *, trace=None):
        trace = trace or _CallbackTrace()
        if not state.startswith('xl.') or not code or len(code) > 512:
            raise Denied()
        data = await run_in_threadpool(self._take, 'oauth', state[3:], trace)
        trace.stage = 'configuration'
        corp, _, secret = await run_in_threadpool(self._current, data)
        # Isolate the provider token cache by exact application configuration.
        trace.stage = 'provider_token'
        info = await self.oauth.exchange_code(
            code, org_id=data['org'] + ':desktop:' + data['fingerprint'],
            corp_id=corp, agent_secret=secret, on_identity_lookup=trace.identity_lookup,
        )
        trace.identity_lookup()
        if not info.get('userid'):
            raise Forbidden()
        return await run_in_threadpool(self._finish, data, corp, info['userid'], trace)


async def callback_response(provider, state, code):
    request_id = secrets.token_hex(16)
    trace = _CallbackTrace()
    try:
        if provider is None:
            trace.stage = 'configuration'
            raise Denied()
        response = await provider.callback(state, code, trace=trace)
    except Exception as exc:
        # No raw exception, identity, ticket, URL, SQL or third-party message.
        kind, error = trace.failure(exc)
        sqlstate = getattr(exc, 'sqlstate', None) if isinstance(exc, DatabaseError) else None
        if sqlstate not in {'42501', '42703', '42P01', '42883', '55P03', '23503', '23505', '40P01'}:
            sqlstate = '-'
        logger.warning('Desktop WeCom | request_id={} stage={} kind={} error={} sqlstate={}',
                       request_id, trace.stage, kind, error, sqlstate)
        response = HTMLResponse(
            f'登录未完成，请返回小蓝重试。<br>错误码 {error}<br>请求编号 {request_id}',
            status_code=400, headers={'X-Error-Code': error},
        )
    response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                             'X-Request-Id': request_id})
    return response
