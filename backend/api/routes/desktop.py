"""Explicit, server-owned assembly. The default website does not enable desktop access."""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from api.deps import OrgCtx
from api.routes.desktop_auth import Limited, phone_router
from api.routes.desktop_chat import chat_router
from api.routes.desktop_images import image_router
from services.desktop_inference import (
    _hash, _header, InferenceError, InferenceRoute, Principal, authorize, bind_inference,
)
from services.desktop_recovery import DesktopRecovery


@dataclass(frozen=True)
class DesktopServices:
    sessions: object
    identity: object
    sms: object
    wecom: object
    catalog: object
    ledger: object
    enforce_limit: object
    chat: object
    images: object
    videos: object = None
    image_queue: object = None
    workspace: object = None


def mount_desktop(app, config: DesktopServices):
    if any(value is None for k, value in vars(config).items() if k not in ('videos', 'image_queue', 'workspace')):
        raise ValueError('Incomplete desktop configuration')
    app.state.desktop_image_queue = config.image_queue
    app.state.desktop_wecom = config.wecom
    app.state.desktop_workspace = config.workspace
    app.state.desktop_recovery = DesktopRecovery(
        config.ledger, config.images, config.videos, workspace=config.workspace, catalog=config.catalog,
        enabled_orgs=getattr(config.sessions, 'enabled_orgs', frozenset()),
    )
    if config.workspace is not None:
        from api.routes.desktop_workspace import workspace_router
        app.include_router(workspace_router(config.workspace))
    if config.videos is not None:
        from services.desktop_video import video_router
        app.include_router(video_router(config.catalog, config.videos, config.sessions.redis))
    bind_inference(app, sessions=config.sessions, ledger=config.ledger,
                   enforce_limit=config.enforce_limit, permits=config.catalog.permits)
    app.include_router(phone_router(
        sessions=config.sessions, identity=config.identity, sms=config.sms,
        enforce_limit=config.enforce_limit, wecom=config.wecom, model_catalog=config.catalog))
    app.include_router(chat_router(catalog=config.catalog, provider=config.chat))
    app.include_router(image_router(catalog=config.catalog, provider=config.images))

    receipts = APIRouter(route_class=InferenceRoute)

    @receipts.get('/api/desktop/requests/lookup')
    async def lookup(request: Request):
        actor = await authorize(request)
        key = _header(request, 'idempotency-key')
        path = _header(request, 'x-original-path')
        if not re.fullmatch(r'[!-~]{1,128}', key) or path not in (
            '/api/v1/images/edits', '/api/v1/images/generations',
            '/api/v1/chat/completions', '/api/v1/videos/generations',
        ):
            raise InferenceError(400, 'invalid_request', '请提供原请求路径和幂等键')
        return await run_in_threadpool(config.ledger.lookup, actor, path, _hash(key))

    @receipts.get('/api/desktop/requests/{request_id}')
    async def receipt(request_id: UUID, request: Request):
        actor = await authorize(request)
        result = await run_in_threadpool(config.ledger.status, actor, request_id)
        return {'request_id': str(request_id), **result}

    @receipts.post('/api/desktop/requests/{request_id}/cancel')
    async def cancel_image(request_id: UUID, request: Request):
        actor = await authorize(request)
        if config.image_queue is None:
            raise InferenceError(400, 'unsupported_capability', '暂不支持图片任务取消')
        return await run_in_threadpool(config.ledger.cancel_image, actor, request_id)

    from api.routes.desktop_ws import bind_desktop_ws
    from api.routes.desktop_image_status import image_status_router
    bind_desktop_ws(app, receipts, config)
    app.include_router(image_status_router(config.ledger))
    app.include_router(receipts)

    @app.get('/api/org/desktop/usage')
    def employee_usage(request: Request, org: OrgCtx, since: datetime, until: datetime):
        # Website org administration only. A desktop bearer is never a website JWT.
        if not org.org_id or org.org_role not in ('owner', 'admin'):
            raise HTTPException(403, '企业管理权限不足')
        if not since.tzinfo or not until.tzinfo or not timedelta() < until-since <= timedelta(days=31):
            raise HTTPException(400, '请指定带时区且不超过 31 天的时间范围')
        try:
            config.enforce_limit(request, 'usage', str(org.user_id))
            actor = Principal(org.org_id, org.user_id, str(uuid4()))
            return {'data': config.ledger.usage(actor, since, until)}
        except Limited as exc:
            raise HTTPException(429, '请稍后再试', headers={'Retry-After': str(exc.seconds)}) from None
        except InferenceError as exc:
            raise HTTPException(exc.status, exc.message) from None


def build_desktop(*, db, redis, enabled_orgs, public_origin, model_base_url,
                  frame_origins, quotas, access_seconds, family_seconds,
                  enterprise_grant, price_version, chat_models, chat, images, sms,
                  require_subscription=True, videos=None, workspace=None):
    """Explicit composition root. Never derive enterprise policy from incoming requests."""
    from api.routes.desktop_auth import RedisDesktopLimit
    from services.desktop_catalog import DesktopCatalog, SubscribedModels
    from services.desktop_identity import DesktopIdentity
    from services.desktop_ledger import DesktopLedger
    from services.desktop_image_queue import DesktopImageQueue
    from services.desktop_sessions import PersistentDesktopSessions
    from services.desktop_wecom import DesktopAdmission, DesktopWecom
    from services.wecom_oauth_service import WecomOAuthService

    required = {'qr', 'bootstrap', 'logout', 'usage', 'start', 'send', 'verify', 'result', 'exchange', 'refresh', 'cancel',
                '/api/v1/models', '/api/v1/chat/completions', '/api/v1/images/generations',
                '/api/v1/images/edits', '/api/v1/images/{request_id}',
                '/api/desktop/requests/lookup', '/api/desktop/requests/{request_id}'}
    if videos is not None:
        required.update(('/api/v1/videos/estimate', '/api/v1/videos/generations', '/api/v1/videos/{request_id}'))
    if workspace is not None:
        from api.routes.desktop_workspace import WORKSPACE_QUOTAS
        required.update(WORKSPACE_QUOTAS)
    if missing := required.difference(quotas):
        raise ValueError(f'Missing desktop quotas: {sorted(missing)}')
    orgs = frozenset(enabled_orgs)
    identity = DesktopIdentity(db, orgs, model_base_url=model_base_url)
    sessions = PersistentDesktopSessions(redis, identity.is_member, db=db, enabled_orgs=orgs,
                                         access_seconds=access_seconds, family_seconds=family_seconds)
    wecom = DesktopWecom(sessions, WecomOAuthService(db), public_origin=public_origin,
                          frame_origins=frame_origins, admission=DesktopAdmission(db))
    allow = enterprise_grant if require_subscription is False else SubscribedModels(db, enterprise_grant)

    outputs_enabled = workspace is not None and getattr(workspace, 'outputs', True)

    def outputs_ready():
        from services.desktop_output_archive import archive_available
        return archive_available(db.pool)

    catalog = DesktopCatalog(allow=allow, chats=chat_models, videos=videos is not None,
                             async_queue=True, claim_rate=quotas['/api/v1/images/{request_id}'],
                             workspace_chat=workspace is not None and getattr(workspace, 'chat', True),
                             workspace_edit=getattr(workspace, 'edit', True),
                             workspace_ready=workspace.available if workspace is not None else None,
                             workspace_outputs_ready=outputs_ready if outputs_enabled else None)
    ledger = DesktopLedger(db.pool, price_version=price_version, redis=redis,
                           archive_outputs=outputs_enabled)
    queue = DesktopImageQueue(ledger, catalog, images, workspace=workspace)
    quotas = dict(quotas)
    quotas.setdefault('/api/desktop/ws-ticket', 30)
    quotas.setdefault('/api/desktop/images/status', 60)
    quotas.setdefault('/api/desktop/requests/{request_id}/cancel',
                      quotas['/api/desktop/requests/{request_id}'])
    return DesktopServices(sessions, identity, sms, wecom, catalog, ledger,
                           RedisDesktopLimit(redis, quotas), chat, images, videos, queue, workspace)
