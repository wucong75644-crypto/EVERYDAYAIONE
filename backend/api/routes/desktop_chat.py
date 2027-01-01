"""Authenticated single-sampling chat, without the website task or Agent loop."""

import asyncio
import json
from contextlib import aclosing

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from loguru import logger
from starlette.concurrency import run_in_threadpool

from core.exceptions import TaskQueueFullError
from services.desktop_chat_limits import INLINE_BYTES
from services import desktop_chat_capacity, desktop_chat_media, desktop_workspace_inputs
from services.adapters.dashscope.chat_adapter import DashScopeAPIError
from services.adapters.types import ProviderUnavailableError
from services.adapters.factory import get_model_config
from services.desktop_chat import ChatRequest, Completion, actual_credits, estimate_credits
from services.desktop_inference import InferenceError, InferenceRoute, authorize, reserve
from services.desktop_kie_gateway import KieSession
from services.desktop_kie_messages import build_payload
from services.desktop_kie_models import KIE_CHATS, valid_cost
from services.desktop_kie_provider import KieConnectionTimeout, KieNotConnected, KieRejected
from services.desktop_sessions import AccessExpired, Denied, Forbidden
from services.model_dispatch import DispatchEvidence
from services.model_gateway import ModelCallRequest, ModelGatewaySession, ModelGatewayTimeoutError


async def _renew_chat_slot(limiter, args):
    while True:
        await asyncio.sleep(45)
        try:
            if not await limiter.renew_desktop_chat(*args):
                return
        except Exception:
            logger.warning('Desktop chat lease renewal pending | request_id={}', args[-1])


async def _acquire_chat_slot(request, actor):
    """Use the authenticated employee's website limit before any ledger operation."""
    if getattr(request.app.state, 'desktop_image_queue', None) is None:
        return
    from api.deps import get_task_limit_service
    try:
        limiter = await get_task_limit_service()
        if limiter is None:
            raise RuntimeError('No shared task limiter')
        # The request UUID is server-generated. Register cleanup before Redis I/O
        # so even loss of the acquire reply cannot strand a successful allocation.
        args = (str(actor.user_id), 'desktop-chat', str(actor.org_id), actor.request_id)
        request.scope['desktop.chat_slot'] = (limiter, args)
        await limiter.acquire_image_slot(args[0], args[1], args[3], args[2])
        request.scope['desktop.chat_heartbeat'] = asyncio.create_task(_renew_chat_slot(limiter, args))
    except TaskQueueFullError:
        raise InferenceError(429, 'task_queue_full', '员工活跃任务已满，请稍后再试') from None
    except Exception:
        raise InferenceError(503, 'service_unavailable', '任务计数暂不可用') from None


class _ChatRoute(InferenceRoute):
    async def before_body(self, request, length):
        if length >= 512 << 10:
            await desktop_chat_media.admit(request.scope)
            if length > INLINE_BYTES:
                actor = request.state.desktop_actor
                await desktop_chat_capacity.acquire(request.scope, actor.user_id)
            elif desktop_chat_capacity.available_mib() < 512:
                raise desktop_chat_capacity.busy()
            # Starlette caches these bytes for FastAPI. Reject dense JSON
            # before it fans out into hundreds of thousands of Python objects.
            raw = await request.body()
            if len(raw) != length:
                raise InferenceError(400, 'invalid_request', '请求长度不符')
            # A slow upload can outlive the original headroom measurement.
            if desktop_chat_capacity.available_mib() < (1536 if length > INLINE_BYTES else 512):
                raise desktop_chat_capacity.busy()
            try:
                request.scope['desktop.structure'] = await run_in_threadpool(
                    desktop_chat_capacity.check_structure, raw)
            except ValueError:
                raise InferenceError(400, 'invalid_request', '请求结构过于复杂或编码无效') from None
            request.scope['desktop.chat_bytes'] = length

    async def handle(self, scope, receive, send):
        try:
            await super().handle(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await desktop_chat_capacity.release(scope)
            desktop_chat_media.release(scope)
            held = scope.pop('desktop.chat_slot', None)
            if held:
                limiter, args = held
                with anyio.CancelScope(shield=True):
                    heartbeat = scope.pop('desktop.chat_heartbeat', None)
                    if heartbeat:
                        heartbeat.cancel()
                        await asyncio.gather(heartbeat, return_exceptions=True)
                    await limiter.release(*args)


class _EventStream(StreamingResponse):
    """Close a suspended provider even when ASGI send() fails between frames."""

    def __init__(self, events, session, op):
        super().__init__(events, media_type='text/event-stream',
                         headers={'X-Accel-Buffering': 'no'})
        self.session = session
        self.op = op

    async def stream_response(self, send):
        try:
            # If sending HTTP headers fails the async generator never starts.
            # This is a confirmed no-submit, unlike a disconnect after streaming.
            try:
                await send(dict(type='http.response.start', status=self.status_code,
                                headers=self.raw_headers))
            except BaseException:
                with anyio.CancelScope(shield=True):
                    try:
                        await self.op.failed()
                    finally:
                        await self.session.close()
                raise
            async for frame in self.body_iterator:
                await send(dict(type='http.response.body', body=frame.encode(), more_body=True))
            await send(dict(type='http.response.body', body=b'', more_body=False))
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


def _error(exc):
    if isinstance(exc, InferenceError):
        return exc
    if isinstance(exc, TimeoutError):
        return InferenceError(504, 'upstream_timeout', '模型响应超时')
    return InferenceError(502, 'upstream_error', '模型响应异常')


def _safe_rejection(exc):
    # Never emit raw provider messages, arbitrary identifiers or echoed user data.
    codes = {'InvalidParameter', 'InvalidParameter.ParameterError', 'InvalidRequest',
             'invalid_request_error', 'ModelNotFound', 'model_not_found', 'AccessDenied',
             'CommodityNotPurchased', 'DataInspectionFailed', 'PermissionDenied',
             'ModelAccessDenied', 'ModelNotOpen', 'Throttling.AllocationQuota', 'insufficient_quota'}
    code = exc.error_code if exc.error_code in codes else 'other'
    message = (exc.provider_message or '').lower()
    for field in ('enable_thinking', 'stream_options', 'max_tokens', 'tool_choice', 'temperature'):
        if field in message:
            return code, field
    if any(word in message for word in ('permission', 'not activated', 'not enabled', 'not purchased')):
        return code, 'access'
    return code, 'unspecified'


async def _sample(session, args, op, completion, maximum):
    rejected = False
    try:
        async with aclosing(session.stream_chat(**args)) as chunks:
            async for chunk in chunks:
                delta = completion.consume(chunk)
                if delta:
                    yield delta
        completion.verify()
    except (ProviderUnavailableError, ModelGatewayTimeoutError, DashScopeAPIError, KieRejected, KieNotConnected) as exc:
        if isinstance(exc, DashScopeAPIError):
            logger.warning(
                'Desktop chat upstream failed | request_id={} model={} status={} rejected={} code={} hint={}',
                op.request_id, session.model_id, exc.status_code, exc.request_rejected, *_safe_rejection(exc),
            )
        rejected = completion.first and (
            isinstance(exc, (ProviderUnavailableError, KieRejected))
            or (type(session) is KieSession and session.request.retry_policy is None
                and isinstance(exc, (KieConnectionTimeout, KieNotConnected)))
            or (isinstance(exc, ModelGatewayTimeoutError) and exc.phase == 'queue')
            or (isinstance(exc, DashScopeAPIError) and exc.request_rejected)
        )
        raise
    finally:
        # A client disconnect is not proof of rejection. Only supplier usage can
        # settle a partial generation. Unknown acceptance stays in reconciliation.
        with anyio.CancelScope(shield=True):
            try:
                # Close an unused dispatch path before any settlement await, including
                # explicit rejections. A cancelled child may still hold the same object.
                evidence = completion.dispatch_evidence
                unsent = evidence is not None and evidence.seal_if_unsent()
                if completion.usage:
                    if session.model_id in KIE_CHATS:
                        actual = completion.api_credits
                        valid = valid_cost(actual, maximum)
                    else:
                        actual = actual_credits(session, completion.usage, completion.api_credits)
                        valid = type(actual) is int and 0 <= actual <= maximum
                    if not valid:
                        await op.uncertain()
                        raise InferenceError(503, 'service_unavailable', '费用待核对')
                    from services.desktop_receipt_usage import chat_metrics
                    await op.finish(actual, chat_metrics(completion))
                elif rejected or unsent:
                    plan = args.get('_kie_cache')
                    if plan is not None:
                        await plan.ticket.abandon()
                    await op.failed()
                else:
                    await op.uncertain()
            finally:
                await session.close()


async def _events(session, args, op, completion, maximum, include_usage):
    try:
        async with aclosing(_sample(session, args, op, completion, maximum)) as output:
            async for delta in output:
                yield completion.event(delta)
        yield completion.event(finish=True)
        if include_usage:
            yield completion.event(usage=True)
        yield 'data: [DONE]\n\n'
    except Exception as exc:
        error = _error(exc)
        payload = dict(request_id=op.request_id, error=dict(
            type='server_error', code=error.code, message=error.message, param=None,
        ))
        yield 'event: error\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n'


def chat_router(*, catalog, provider):
    """provider is a ModelGateway instance with a trusted one-attempt adapter factory."""
    router = APIRouter(prefix='/api/v1', route_class=_ChatRoute)

    @router.get('/models')
    async def models(request: Request):
        actor = await authorize(request)
        return await run_in_threadpool(catalog.models, actor.org_id, actor.user_id)

    @router.post('/chat/completions')
    async def chat(body: ChatRequest, request: Request):
        actor = await authorize(request)
        model = await run_in_threadpool(catalog.chat, actor.org_id, actor.user_id, body.model)
        if model.model_id.startswith('claude-'):
            try:
                await run_in_threadpool(desktop_chat_capacity.check_arguments, body.messages,
                                        request.scope.get('desktop.structure', 0))
            except ValueError:
                raise InferenceError(400, 'invalid_request', '工具参数结构过于复杂') from None
        payload = await desktop_chat_media.billing_payload(request.scope, body, model)
        args = body.sampling(model)
        await _acquire_chat_slot(request, actor)
        assets = await desktop_workspace_inputs.resolve_chat(request, actor, args['messages'])

        kie = KIE_CHATS.get(model.model_id)
        if kie:
            args['stream'] = body.stream
            # Check all wire constraints before touching the balance.
            validated_wire = await run_in_threadpool(build_payload, model.model_id, args)


        async def recheck():
            try:
                await op.check()
                await desktop_workspace_inputs.recheck_assets(request, actor, assets)
                desktop_workspace_inputs.check_deadline(request)
                if await run_in_threadpool(catalog.chat, actor.org_id, actor.user_id, body.model) != model:
                    raise InferenceError(403, 'model_forbidden', '模型权限已变更')
            except Forbidden:
                raise InferenceError(403, 'org_forbidden', '当前组织不可用') from None
            except AccessExpired:
                raise InferenceError(401, 'token_expired', '请刷新凭据') from None
            except Denied:
                raise InferenceError(401, 'session_revoked', '请重新登录') from None

        evidence = DispatchEvidence()
        session = provider.open_chat(ModelCallRequest(
            dispatch_evidence=evidence,
            before_provider=recheck,
            model_id=model.model_id, org_id=actor.org_id, request_id=actor.request_id,
        ))
        try:
            if session.model_id != model.model_id:
                raise InferenceError(503, 'service_unavailable', '模型配置异常')
            if kie:
                from services.desktop_kie_cache import plan_cache
                branches = request.headers.getlist('X-Cache-Branch')
                decision = args['_kie_decision'] = dict(scope='none', reason='invalid_branch')
                if len(branches) <= 1 and request.headers.get('Idempotency-Key'):
                    ticket = await plan_cache(model.model_id, args, actor, branches[0] if branches else None,
                                              request.headers['Idempotency-Key'], diagnostic=decision,
                                              validated_wire=validated_wire)
                    if ticket is not None:
                        args['_kie_cache'] = ticket
                del validated_wire
            # Bound native token pricing against the configured provider window.
            # Never estimate a lower limit from untrusted client token counts.
            maximum = kie.hold(args['max_tokens'], explicit=bool(args.get('_kie_cache'))) if kie else estimate_credits(session,
                input_tokens=get_model_config(model.model_id).context_window,
                output_tokens=args['max_tokens'],
            )
            if type(maximum) is not int or maximum <= 0:
                raise InferenceError(503, 'service_unavailable', '模型费用上限不可用')
            desktop_workspace_inputs.check_deadline(request)
            op = await reserve(request, actor, model.alias, model.model_id,
                               payload, maximum)
            if kie:
                args['_kie_order'] = op.request_id
            completion = Completion(op.request_id, body)
            await op.dispatch()
            if type(session) in (ModelGatewaySession, KieSession) and session.request.dispatch_evidence is evidence:
                completion.dispatch_evidence = evidence
        except (Exception, asyncio.CancelledError):
            with anyio.CancelScope(shield=True):
                plan = args.get('_kie_cache')
                if plan is not None:
                    await plan.ticket.abandon()
                await session.close()
            raise
        if body.stream:
            include = body.stream_options and body.stream_options.include_usage
            return _EventStream(_events(session, args, op, completion, maximum, include),
                                session, op)
        try:
            async with aclosing(_sample(session, args, op, completion, maximum)) as output:
                async for _ in output:
                    pass
            return completion.response()
        except Exception as exc:
            raise _error(exc) from None

    return router
