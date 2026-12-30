"""
FastAPI 应用入口

EVERYDAYAI - AI 图片/视频生成平台后端服务
"""

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from loguru import logger
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api.routes import (
    admin_users, audio, auth, conversation, detail_project, ecom_requirement, error_monitor, file, health, image, image_ecom,
    kuaimai_external, memory, message, models, org, org_members_assignments,
    pdd, qimen, scheduled_tasks, change_sets, subscription, task, webhook, wecom, wecom_auth,
    wecom_chat_targets, ws, skills, skill_admin, skill_creation, ecommerce_image_plans, agent_reach,
)
from core.config import get_settings
from core.database_guard import DatabaseReadyMiddleware, api_lifespan, require_database_ready
from core.exceptions import AppException
from core.local_db import RowNotFoundError
from core.limiter import limiter
from core.redis import RedisClient
from core.logging_config import setup_logging
from core.desktop_privacy import QR_SUCCESS_POLICY, filter_event, protect_access_log, protect_http_logs
from services.background_task_worker import BackgroundTaskWorker
from services.websocket_manager import ws_manager

# ============================================================
# 应用初始化：日志和错误监控
# ============================================================

# 1. 配置日志（文件 + 控制台）
setup_logging()
protect_access_log()
protect_http_logs()


# 1.5 时间事实层 sanity check（设计文档：docs/document/TECH_ERP时间准确性架构.md §11.3）
def _time_arch_sanity_check() -> None:
    """启动时校验时区/tzdata 配置，失败 fail-fast。

    可设 SKIP_TIME_SANITY_CHECK=1 跳过（仅灾难恢复用）。
    """
    if os.environ.get("SKIP_TIME_SANITY_CHECK") == "1":
        logger.warning("[time-arch] SKIP_TIME_SANITY_CHECK=1，跳过时区校验")
        return

    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            tz = ZoneInfo("Asia/Shanghai")
        except ZoneInfoNotFoundError as e:
            raise RuntimeError(
                "tzdata 不可用，无法加载 Asia/Shanghai。"
                "请确保容器/服务器安装了 tzdata 包，"
                "或运行 pip install tzdata。"
                f"原始错误: {e}"
            )

        from datetime import datetime
        now_local = datetime.now(tz)
        process_tz = os.environ.get("TZ", "(unset)")
        logger.info(
            f"[time-arch] sanity check ok | "
            f"now={now_local.strftime('%Y-%m-%d %H:%M:%S %Z')} | "
            f"TZ_env={process_tz} | tzdata=Asia/Shanghai"
        )

        # 检查 chinese-calendar 库覆盖年份
        from utils.holiday import check_coverage_at_startup
        check_coverage_at_startup()

        # 工具域注册完整性校验
        # org_id 传非 None 值触发 ERP 工具加载，确保校验覆盖全量工具
        from config.chat_tools import get_chat_specs
        from config.tool_domains import missing_domains
        from services.tools.catalog import definition_registry
        registry = definition_registry()
        _all_names = {spec.name for spec in get_chat_specs("__startup_check__", registry)}
        _missing = missing_domains(registry, _all_names)
        if _missing:
            logger.warning(
                f"[tool-domains] 未注册域的工具（默认拒绝访问）: {_missing}"
            )
        else:
            logger.info("[tool-domains] 所有工具域注册完整")
    except Exception as e:
        logger.error(f"[time-arch] sanity check FAILED | {e}")
        raise


_time_arch_sanity_check()

# 2. 配置 Sentry 错误监控（可选）
settings = get_settings()
if settings.sentry_dsn:
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        before_send=filter_event,
        before_send_transaction=filter_event,
        environment=settings.environment,
        traces_sample_rate=0.1,  # 性能监控采样率（10%）
        profiles_sample_rate=0.1,  # 性能分析采样率（10%）
    )
    logger.info(f"Sentry initialized | environment={settings.environment}")
else:
    logger.info("Sentry not configured | using log files only")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """添加安全响应头中间件"""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)

        # 防止点击劫持（SAMEORIGIN 允许同域 iframe，企微扫码 SDK 需要）
        response.headers["X-Frame-Options"] = "SAMEORIGIN"

        # 防止 MIME 类型嗅探
        response.headers["X-Content-Type-Options"] = "nosniff"

        # XSS 保护
        response.headers["X-XSS-Protection"] = "1; mode=block"

        # 强制 HTTPS（仅生产环境）
        settings = get_settings()
        if not settings.app_debug:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        # Content Security Policy
        # 开发环境：保留 unsafe-inline 以支持 Vite HMR（热模块替换）
        # 生产环境：移除 unsafe-eval 和 unsafe-inline，使用严格策略
        # 未来优化：实现 nonce 或 hash 机制进一步提升安全性（见 docs/TECH_DEBT.md）
        if settings.app_debug:
            # 开发环境 CSP：允许内联脚本和样式（Vite 需要）
            csp_policy = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://wwcdn.weixin.qq.com; "  # Vite HMR + 企微 SDK
                "style-src 'self' 'unsafe-inline'; "  # Vite 样式注入需要
                "img-src 'self' data: https://*.aliyuncs.com https://cdn.everydayai.com.cn; "
                "media-src 'self' blob: https:; "
                "font-src 'self' data:; "
                "connect-src 'self' https://api.kie.ai ws://localhost:*; "
                "frame-src https://login.work.weixin.qq.com https://www.youtube-nocookie.com https://player.bilibili.com https://player.vimeo.com; "  # 企微扫码和受控视频播放器
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; "
                "upgrade-insecure-requests;"
            )
        else:
            # 生产环境 CSP：严格策略，禁止 unsafe-eval 和 unsafe-inline
            csp_policy = (
                "default-src 'self'; "
                "script-src 'self' https://wwcdn.weixin.qq.com; "  # 企微扫码 SDK
                "style-src 'self'; "
                "img-src 'self' data: https://*.aliyuncs.com https://cdn.everydayai.com.cn; "
                "media-src 'self' blob: https:; "
                "font-src 'self' data:; "
                "connect-src 'self' https://api.kie.ai; "
                "frame-src https://login.work.weixin.qq.com https://www.youtube-nocookie.com https://player.bilibili.com https://player.vimeo.com; "  # 企微扫码和受控视频播放器
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; "
                "upgrade-insecure-requests;"
            )
        # Only preserve policies set by the QR renderer or its verified HTML completion.
        page_policy = response.headers.get("Content-Security-Policy", "")
        qr_page = (request.url.path == "/api/desktop/auth/qr"
                   and "frame-ancestors " in page_policy and "script-src 'nonce-" in page_policy)
        qr_success = (request.url.path == "/api/auth/wecom/callback"
                      and page_policy == QR_SUCCESS_POLICY)
        if ((qr_page or qr_success) and response.status_code == 200
                and response.headers.get("Content-Type", "").startswith("text/html")):
            del response.headers["X-Frame-Options"]
        else:
            response.headers["Content-Security-Policy"] = csp_policy

        # 推荐策略
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

        # 权限策略
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        return response


async def _recover_startup_tasks(db):
    # 恢复孤儿任务：部署重启后，将中断的流式内容从 tasks.accumulated_content 回写到 messages 表
    # 用 Redis 锁确保多 worker 只执行一次
    _recovery_lock = await RedisClient.acquire_lock("orphan_task_recovery", timeout=30)
    if _recovery_lock:
        try:
            from services.task_recovery import recover_orphan_tasks
            recovered = await recover_orphan_tasks(db)
            if recovered > 0:
                logger.info(f"Orphan task recovery completed | recovered={recovered}")
        except Exception as e:
            logger.error(f"Orphan task recovery failed (non-critical) | error={e}")
        finally:
            await RedisClient.release_lock("orphan_task_recovery", _recovery_lock)

    # 落锚自愈：扫描 status='interrupted' 但 tasks 表不一致的项目，以 messages 为准重建
    # 详见 docs/document/TECH_用户中断与恢复机制.md §17.4
    _reconcile_lock = await RedisClient.acquire_lock("interrupt_anchor_reconcile", timeout=30)
    if _reconcile_lock:
        try:
            from services.handlers.interrupt_anchor import reconcile_interrupted_messages
            result = await reconcile_interrupted_messages(db)
            if result.get("reconciled", 0) > 0:
                logger.info(
                    f"Interrupt anchor reconcile completed | "
                    f"scanned={result.get('scanned')} | reconciled={result.get('reconciled')}"
                )
        except Exception as e:
            logger.error(f"Interrupt anchor reconcile failed (non-critical) | error={e}")
        finally:
            await RedisClient.release_lock("interrupt_anchor_reconcile", _reconcile_lock)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    async with api_lifespan(app, _running_lifespan):
        yield


@asynccontextmanager
async def _running_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    应用生命周期管理

    启动时初始化资源，关闭时清理资源。
    """
    settings = get_settings()
    if settings.web_chat_uses_actor and not settings.conversation_actor_worker_enabled:
        raise RuntimeError("Web 聊天使用 Actor 入队时必须启用 CONVERSATION_ACTOR_WORKER_ENABLED")
    logger.info(f"Starting EVERYDAYAI API | env={settings.app_env}")

    # 初始化 Redis 连接
    try:
        await RedisClient.get_client()
        logger.info("Redis 连接初始化成功")
    except Exception as e:
        logger.warning(f"Redis 连接失败，限流功能降级 | error={e}")

    # 启动 WebSocket Redis Pub/Sub 监听（跨 Worker 消息投递）
    await ws_manager.start_redis_listener()

    # 预热 Mem0 记忆服务连接（避免首次请求慢）
    try:
        from services.memory_config import _get_mem0
        mem0 = await _get_mem0()
        if mem0:
            logger.info("Mem0 connection pre-warmed successfully")
        else:
            logger.info("Mem0 not configured, memory feature disabled")
    except Exception as e:
        logger.warning(f"Mem0 pre-warm failed (non-critical) | error={e}")

    # This pool is also used by memory, metrics and file-asset auditing.
    # Warm shared infrastructure without loading any retired knowledge/seed.
    try:
        from services.knowledge_config import _get_pg_pool
        await _get_pg_pool()
    except Exception as e:
        logger.warning(f"Shared telemetry database warmup failed | error={type(e).__name__}")

    # 启动后台任务工作器
    from core.database import get_db
    import asyncio

    db = get_db()

    # OrgScopedDB schema 反射：扫描含 org_id 的复合唯一索引所属的表，
    # 让 upsert on_conflict 自动追加 ",org_id" 仅对真正有此索引的表生效，
    # 避免对 messages/tasks 等 PK 仅 id 的表生成无效 ON CONFLICT 子句。
    try:
        from core.org_scoped_db import load_composite_org_id_tables
        load_composite_org_id_tables(db)
    except Exception as e:
        logger.error(
            f"OrgScopedDB schema reflection failed (non-critical) | error={e}"
        )

    require_database_ready()
    await _recover_startup_tasks(db)

    # NAS 替代后不再需要 staging 文件清理（NAS 容量充足）

    # pending_interaction was retired by migration 112. Do not query its
    # removed table during startup or recreate it in development bootstraps.

    worker = BackgroundTaskWorker(db)
    desktop_images = getattr(app.state, "desktop_image_queue", None)
    if desktop_images is not None:
        worker.bind_desktop_images(desktop_images)
    worker_task = asyncio.create_task(worker.start())
    logger.info("BackgroundTaskWorker started")
    from services.knowledge_workspace.derivation_jobs import DerivationWorker
    knowledge_worker = DerivationWorker(db.pool)
    knowledge_worker_task = asyncio.create_task(knowledge_worker.run())
    from services.knowledge_workspace.ai_journal_worker import JournalWorker
    journal_worker = JournalWorker(db.pool)
    journal_worker_task = asyncio.create_task(journal_worker.run())

    # 全局错误监控（loguru ERROR sink → DB 持久化 + 致命级推企微）
    import os
    from core.database import get_async_db, close_async_db
    _error_monitor_db = await get_async_db()
    from core.error_alert_sink import error_log_consumer, error_log_cleanup_loop
    from core.message_idempotency_cleanup import message_idempotency_cleanup_loop
    error_consumer_task = asyncio.create_task(error_log_consumer(_error_monitor_db))
    error_cleanup_task = asyncio.create_task(error_log_cleanup_loop(_error_monitor_db))
    idempotency_cleanup_task = asyncio.create_task(
        message_idempotency_cleanup_loop(_error_monitor_db)
    )

    # 以下后台任务已迁移到 everydayai-sync.service 独立进程，避免与 API 进程争抢
    # DB 连接池 + 简化生命周期管理：
    #   - ErpSyncOrchestrator + erp_healthcheck（原 leader election 已废弃）
    #   - kuaimai_external_sync_loop（每天 10:00 拉 thinktank/viperp）
    #   - oss_purge_loop（每天 03:00 清理 OSS）
    # 企微智能机器人 WS 长连接已拆为独立进程（wecom_ws_runner.py），由 everydayai-wecom.service 管理

    # 有状态代码执行 Kernel 管理器
    from services.sandbox.kernel_manager import KernelManager, set_kernel_manager
    _nsjail_cfg = os.path.join(os.path.dirname(__file__), "..", "deploy", "sandbox.cfg")
    _nsjail_cfg = _nsjail_cfg if os.path.exists(_nsjail_cfg) else None
    _kernel_manager = KernelManager(nsjail_cfg=_nsjail_cfg)
    await _kernel_manager.start()
    set_kernel_manager(_kernel_manager)
    logger.info(f"KernelManager started | nsjail={'enabled' if _nsjail_cfg else 'disabled'}")

    from services.kie_video_mcp import mcp
    from services.kie_mcp_task_flow import worker_loop
    from contextlib import suppress
    import asyncio
    async with mcp.session_manager.run():
        personal_worker = asyncio.create_task(worker_loop()) if settings.kie_mcp_token and settings.kie_api_key else None
        recovery = getattr(app.state, "desktop_recovery", None)
        desktop_worker = asyncio.create_task(recovery.run()) if recovery else None
        try:
            yield
        finally:
            if desktop_worker:
                desktop_worker.cancel()
                with suppress(asyncio.CancelledError):
                    await desktop_worker
            if personal_worker:
                personal_worker.cancel()
                with suppress(asyncio.CancelledError):
                    await personal_worker

    await knowledge_worker.stop(knowledge_worker_task)
    await journal_worker.stop(journal_worker_task)
    from services.model_gateway import get_model_gateway
    await get_model_gateway().close()

    # 优雅关闭：通知所有 WebSocket 客户端服务即将重启
    from schemas.websocket import build_server_restarting
    await ws_manager.broadcast_all(build_server_restarting())
    await asyncio.sleep(1)  # 给客户端一点时间接收消息

    # 停止 WebSocket Redis Pub/Sub 监听
    await ws_manager.stop_redis_listener()

    # 停止后台工作器
    await worker.stop()
    image_client = getattr(app.state, "desktop_image_client", None)
    if image_client is not None:
        await image_client.close()
    worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass

    # 停止全局错误监控
    for _t in (error_consumer_task, error_cleanup_task, idempotency_cleanup_task):
        _t.cancel()
        try:
            await _t
        except asyncio.CancelledError:
            pass

    # 关闭 KernelManager（销毁所有 Kernel 进程）
    if _kernel_manager is not None:
        await _kernel_manager.shutdown()
        set_kernel_manager(None)
        logger.info("KernelManager shutdown")

    # 关闭异步数据库连接池
    try:
        from core.database import close_async_db
        await close_async_db()
    except Exception:
        pass

    # 关闭 Redis 连接
    await RedisClient.close()
    logger.info("Shutting down EVERYDAYAI API")


def create_app(*, desktop=None) -> FastAPI:
    """
    创建 FastAPI 应用实例

    Returns:
        配置好的 FastAPI 应用
    """
    settings = get_settings()

    app = FastAPI(
        title="EVERYDAYAI API",
        description="AI 图片/视频生成平台后端服务",
        version="1.0.0",
        docs_url="/docs" if settings.app_debug else None,
        redoc_url="/redoc" if settings.app_debug else None,
        lifespan=lifespan,
    )

    # CORS 配置（从环境变量读取）
    allowed_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Org-Id"],
        expose_headers=["Retry-After"],
    )

    # 安全响应头
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(DatabaseReadyMiddleware)

    # 限流配置
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # 注册异常处理器
    register_exception_handlers(app)

    # 注册路由
    register_routers(app)
    if desktop is not None:
        from api.routes.desktop import mount_desktop
        mount_desktop(app, desktop)

    from services.kie_video_mcp import authenticated_app
    app.mount("/api/kie-mcp", authenticated_app)

    return app


def register_exception_handlers(app: FastAPI) -> None:
    """注册全局异常处理器"""

    from fastapi.exceptions import RequestValidationError

    def is_auth(request: Request) -> bool:
        return request.url.path.startswith(("/api/auth/", "/api/desktop/auth/"))

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        """记录请求校验失败的详细信息"""
        errors = exc.errors()
        if is_auth(request) or request.url.path.startswith(('/api/agent-reach', '/api/admin/kuaimai/login', '/api/admin/xiaolan/releases')):
            # Validation inputs may contain credentials, including malformed bodies.
            errors = [{'type': 'invalid_request', 'loc': ('body',), 'msg': '请求字段不合法'}]
        if is_auth(request):
            logger.warning("ValidationError | path={}", request.url.path)
        else:
            logger.warning(
                f"ValidationError | path={request.url.path} | "
                f"content_type={request.headers.get('content-type', 'N/A')} | "
                f"detail={errors}"
            )
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败",
                    "details": errors,
                }
            },
        )

    @app.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
        """处理应用自定义异常"""
        if is_auth(request):
            logger.warning("AppException | path={} | code={}", request.url.path, exc.code)
        else:
            logger.warning(
                f"AppException | code={exc.code} | message={exc.message} | "
                f"path={request.url.path} | details={exc.details}"
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.exception_handler(RowNotFoundError)
    async def row_not_found_handler(request: Request, exc: RowNotFoundError) -> JSONResponse:
        """single() 查询未找到行 → 404"""
        logger.warning(
            f"Row not found | path={request.url.path} | table={exc.table}"
        )
        return JSONResponse(
            status_code=404,
            content={
                "error": {
                    "code": "NOT_FOUND",
                    "message": "请求的资源不存在",
                    "details": {},
                }
            },
        )

    @app.exception_handler(Exception)
    async def general_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """处理未捕获的异常"""
        if is_auth(request):
            logger.error("Unhandled exception | path={} | kind={}", request.url.path, type(exc).__name__)
        else:
            logger.exception(
                f"Unhandled exception | path={request.url.path} | error={str(exc)}"
            )
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "服务器内部错误，请稍后重试",
                    "details": {},
                }
            },
        )


def register_routers(app: FastAPI) -> None:
    """注册 API 路由"""

    # 健康检查
    app.include_router(health.router, prefix="/api")

    # 认证
    app.include_router(auth.router, prefix="/api")

    from api.routes import knowledge, knowledge_files
    app.include_router(knowledge.router, prefix="/api")
    app.include_router(knowledge_files.router, prefix="/api")

    # 对话
    app.include_router(conversation.router, prefix="/api")
    app.include_router(skills.router, prefix="/api")
    app.include_router(agent_reach.router, prefix="/api")
    from api.routes import social_ops
    app.include_router(social_ops.router, prefix="/api")
    from api.routes import social_analytics
    app.include_router(social_analytics.router, prefix="/api")
    app.include_router(skill_admin.router, prefix="/api")
    app.include_router(skill_admin.scope_router, prefix="/api")
    app.include_router(skill_creation.router, prefix="/api")

    # 消息
    app.include_router(message.router, prefix="/api")
    app.include_router(message.message_router, prefix="/api")  # 独立消息操作

    # 图像上传（生成功能已迁移到 /messages/generate）
    app.include_router(image.router, prefix="/api")

    # 主图详情页草稿
    app.include_router(detail_project.router, prefix="/api")

    # 电商图模式（提示词增强 + 单张重试）
    app.include_router(image_ecom.router, prefix="/api")

    # 电商图 AI 帮写（三套通用创作简报）
    app.include_router(ecom_requirement.router, prefix="/api")
    app.include_router(ecommerce_image_plans.router, prefix="/api")

    # 文件上传（PDF 等文档）
    app.include_router(file.router, prefix="/api")

    # 音频上传
    app.include_router(audio.router, prefix="/api")

    # 记忆
    app.include_router(memory.router, prefix="/api")

    # 任务管理
    app.include_router(task.router, prefix="/api")

    # Webhook 回调（无需用户鉴权，Provider 直接调用）
    app.include_router(webhook.router, prefix="/api")
    from api.routes.kie_mcp_callback import router as kie_callback_router
    app.include_router(kie_callback_router, prefix="/api")

    # 企业微信回调（无需用户鉴权）
    app.include_router(wecom.router, prefix="/api")

    # 企微 OAuth 扫码登录
    app.include_router(wecom_auth.router, prefix="/api")

    # 拼多多开放平台回调（无需用户鉴权）
    app.include_router(pdd.router, prefix="/api")

    # 奇门网关回调（无需用户鉴权，通过签名验证）
    app.include_router(qimen.router, prefix="/api")

    # 企业管理
    app.include_router(org.router, prefix="/api")

    # 模型 + 订阅
    app.include_router(models.router, prefix="/api")
    app.include_router(subscription.router, prefix="/api")

    # 定时任务
    app.include_router(scheduled_tasks.router, prefix="/api")

    # AI ChangeSet 状态/审计时间线（不接管定时任务旧确认链路）
    app.include_router(change_sets.router, prefix="/api")

    # 组织成员任职管理（权限模型 V1）
    app.include_router(org_members_assignments.router, prefix="/api")

    # 企微聊天目标管理（群聊面板）
    app.include_router(wecom_chat_targets.router, prefix="/api")

    # WebSocket
    app.include_router(ws.router, prefix="/api")

    # 系统错误监控
    app.include_router(error_monitor.router, prefix="/api")

    # 管理员用户管理面板（仅 super_admin）
    app.include_router(admin_users.router, prefix="/api")
    from api.routes import xl_updates
    app.include_router(xl_updates.router)

    # 快麦 Web 数据接入（智库 + viperp）
    app.include_router(kuaimai_external.router, prefix="/api")


# 创建应用实例
def server_app(settings):
    if not settings.is_production:
        return create_app()
    from services.desktop_production import build_production
    desktop = build_production(settings)
    application = create_app(desktop=desktop)
    application.state.desktop_image_client = desktop.images.client
    return application


app = server_app(settings)


if __name__ == "__main__":
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.app_debug,
    )
