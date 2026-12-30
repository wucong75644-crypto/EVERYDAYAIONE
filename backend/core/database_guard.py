"""Check both business pools before production startup and on every new connection."""
from contextlib import asynccontextmanager
import os
import sys
import threading

from core.config import get_settings

SERVICE_ROLES = frozenset({"api", "actor", "sync", "wecom"})


def _production():
    return get_settings().is_production or "INVOCATION_ID" in os.environ


class DatabaseGuard:
    def __init__(self, role):
        self.role = role
        self.pid = os.getpid()
        self.failed = threading.Event()
        self.closed = threading.Event()
        self.pool_ready = False

    def check_pool_context(self):
        if os.getpid() != self.pid or self.closed.is_set() or self.failed.is_set():
            raise RuntimeError("database pool unavailable")

    def reject_connection(self):
        self.failed.set()

    def check_ready(self):
        self.check_pool_context()
        if not self.pool_ready:
            raise RuntimeError("database pools warming")

    async def prepare_pool(self):
        from core.database import prepare_release_pool
        self.check_pool_context()
        await prepare_release_pool(self.role)
        self.check_pool_context()
        self.pool_ready = True

    def watch(self):
        # A rejected replacement invalidates the whole process, including
        # synchronous workers which may not return to the event loop.
        while not self.closed.wait(.1):
            if self.failed.is_set():
                os._exit(75)

    async def cleanup(self):
        from core.database import close_release_pools
        self.closed.set()
        self.pool_ready = False
        await close_release_pools()


_current = None


def current_guard():
    return _current


def require_database_ready():
    if _current is not None:
        _current.check_ready()


@asynccontextmanager
async def checked_pools(role):
    global _current
    if not _production():
        yield
        return
    if role not in SERVICE_ROLES:
        raise RuntimeError("unknown service process")
    if _current is not None:
        raise RuntimeError("process already bound")
    guard = _current = DatabaseGuard(role)
    try:
        await guard.prepare_pool()
        threading.Thread(target=guard.watch, daemon=True).start()
        guard.check_ready()
        print(f"RELEASE_POOLS_READY role={role} pid={guard.pid}", file=sys.stderr, flush=True)
        yield
    finally:
        try:
            await guard.cleanup()
        finally:
            _current = None


async def run_worker(role, run):
    async with checked_pools(role):
        return await run()


@asynccontextmanager
async def api_lifespan(app, runtime):
    app.state.database_ready = False
    async with checked_pools("api"):
        async with runtime(app):
            require_database_ready()
            app.state.database_ready = True
            try:
                yield
            finally:
                app.state.database_ready = False


class DatabaseReadyMiddleware:
    """Reject production traffic if ASGI lifespan was skipped or startup failed."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and _production():
            try:
                if _current is None or not getattr(scope["app"].state, "database_ready", False):
                    raise RuntimeError("database unavailable")
                _current.check_ready()
            except RuntimeError:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1013})
                else:
                    from starlette.responses import JSONResponse
                    await JSONResponse({"status": "unavailable"}, status_code=503)(scope, receive, send)
                return
        await self.app(scope, receive, send)
