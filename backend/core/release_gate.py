"""Local admission for controller-managed process generations.

The trusted host publishes leases by atomic rename outside the application.
Production requires a lease, even if the launcher lost all gate variables.
No API, business account or worker writes the lease.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from contextlib import asynccontextmanager


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous lease")
    return result


MANAGED_ROLES = frozenset({"api", "actor", "sync", "wecom"})


class Admission:
    def __init__(self, role):
        self.role = role
        self.pid = os.getpid()
        self.born = time.time_ns()
        self.path = Path(os.environ.get("EVERYDAYAI_RELEASE_GATE", ""))
        self.generation = os.environ.get("EVERYDAYAI_RELEASE_GENERATION")
        self.build = os.environ.get("EVERYDAYAI_RELEASE_BUILD")
        self.revoked = threading.Event()
        self.stop = threading.Event()
        self.active = False
        self.boot = os.environ.get("EVERYDAYAI_RELEASE_BOOT_ID")
        self.probing = False
        self.pool_ready = False
        self.deadline = None
        self.mutex = threading.Lock()

    def valid(self):
        with self.mutex:
            if self.revoked.is_set():
                return False
            try:
                valid = self._read()
            except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                valid = False
            if self.active and not valid:
                self.revoked.set()
            return valid

    def _read(self, *, closed=False):
        p = self.path
        if (os.getpid() != self.pid or not p.is_absolute() or p.resolve() != p
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.generation or "")
                or not re.fullmatch("[a-f0-9]{64}", self.build or "")):
            return False
        if self.probing:
            if (p != Path("/run/everydayai/release-gate.json")
                    or not self.boot or Path("/proc/sys/kernel/random/boot_id").read_text().strip() != self.boot):
                return False
        # A slot-specific ticket is consumed only during pool qualification.
        # wait(), middleware and all work still read the unique live gate.
        if closed and self.probing:
            standby = p.with_name("preheat-" + self.generation + ".json")
            if os.path.lexists(standby):
                p = standby
        parent = p.parent.stat()
        # Only the isolated non-production controller may share our test UID.
        owners = {0} if self.production or self.probing else {0, os.geteuid()}
        if parent.st_uid not in owners or parent.st_mode & 0o022:
            return False
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(fd)
            if (not stat.S_ISREG(s.st_mode) or s.st_uid not in owners
                    or s.st_mode & 0o022 or s.st_nlink != 1 or (not closed and s.st_mtime_ns < self.born)):
                return False
            data = stream.read(65537)
            if len(data) > 65536:
                return False
        doc = json.loads(data, object_pairs_hook=_unique)
        if not isinstance(doc, dict) or set(doc) != {
            "generation", "build", "issued", "expires", "open", "processes"
        }:
            return False
        start, end = doc["issued"], doc["expires"]
        members = doc["processes"]
        now, mono = time.time(), time.monotonic()
        if closed:
            # start precedes process creation. A fresh closed gate allows
            # only read-only qualification, never business admission.
            return (doc["open"] is False and doc["generation"] == self.generation
                    and doc["build"] == self.build and type(start) is int
                    and type(end) is int and 0 < start <= now < end <= start + 60
                    and isinstance(members, dict) and (not members or (
                        set(members) == MANAGED_ROLES
                        and all(isinstance(ids, list) and ids
                                and all(type(pid) is int and pid > 0 for pid in ids)
                                for ids in members.values())
                        and self.pid in members[self.role])))
        if (doc["open"] is not True or doc["build"] != self.build
                or doc["generation"] != self.generation
                or type(start) is not int or type(end) is not int
                or not self.born // 10**9 <= start <= now < end <= start + 60
                or not isinstance(members, dict) or not isinstance(members.get(self.role), list)
                or not all(type(pid) is int and pid > 0 for pid in members[self.role])
                or self.pid not in members[self.role]):
            return False
        if self.deadline is not None:
            previous, cutoff = self.deadline
            if mono >= cutoff or start < previous:
                return False
            if start == previous:
                self.deadline = (start, min(cutoff, mono + end - now))
                return True
        self.deadline = (start, mono + end - now)
        return True

    def check_pool_context(self):
        with self.mutex:
            if (self.stop.is_set() or self.revoked.is_set()
                    or not self._read(closed=not self.active)):
                raise RuntimeError("connection outside managed generation")

    def reject_connection(self):
        # Called by async workers and synchronous pool threads. Leave the
        # running watchdog armed so a failed replacement also retires the PID.
        self.revoked.set()
        self.pool_ready = False

    async def prepare_pool(self):
        if not self.probing:
            return
        self.check_pool_context()
        from core.database import prepare_release_pool
        warming = asyncio.create_task(prepare_release_pool(self.role))
        try:
            while not warming.done():
                self.check_pool_context()
                await asyncio.wait({warming}, timeout=.1)
            await warming
        finally:
            if not warming.done():
                warming.cancel()
            await asyncio.gather(warming, return_exceptions=True)
        self.check_pool_context()
        self.pool_ready = True

    async def cleanup(self):
        self.stop.set()
        self.revoked.set()
        self.pool_ready = False
        if self.probing:
            from core.database import close_release_pools
            await close_release_pools()

    def watch(self):
        # Synchronous workers and blocked event loops must stop too. The
        # supervisor restarts a fresh, initially paused process. Never retry a
        # partially observed external effect from this process.
        while not self.stop.wait(.1):
            if not self.valid():
                os._exit(75)

    async def wait(self):
        while not self.valid():
            if self.revoked.is_set():
                raise RuntimeError("release qualification revoked")
            await asyncio.sleep(.1)
        self.active = True
        threading.Thread(target=self.watch, daemon=True).start()
        require_permit()


_current = None


def _mode():
    from core.config import get_settings
    production = get_settings().is_production or "INVOCATION_ID" in os.environ
    managed = production or any(
        "EVERYDAYAI_RELEASE_" + k in os.environ for k in ("GATE", "BUILD", "GENERATION", "CALLBACKS")
    )
    return production, managed


def bind(role):
    global _current
    production, managed = _mode()
    if not managed:
        return None
    if _current is not None:
        raise RuntimeError("process already bound")
    if role not in MANAGED_ROLES:
        raise RuntimeError("unknown release process")
    _current = Admission(role)
    _current.production = production
    _current.probing = production or _current.boot is not None
    return _current


def pool_lease():
    return _current if _current is not None and _current.probing else None


def require_permit():
    if _current is not None and (not _current.active or not _current.valid()):
        raise RuntimeError("release paused")


async def run_worker(role, run):
    lease = bind(role)
    global _current
    if lease is None:
        return await run()
    if not lease.probing:
        await lease.wait()
        return await run()
    try:
        await lease.prepare_pool()
        await lease.wait()
        await run()
    finally:
        try:
            await lease.cleanup()
        finally:
            _current = None


@asynccontextmanager
async def api_lifespan(app, runtime):
    global _current
    lease = bind("api")
    if lease is None:
        async with runtime(app):
            yield
        return
    app.state.release_ready = False
    finish = asyncio.Event()

    async def admitted():
        await lease.prepare_pool()
        await lease.wait()
        async with runtime(app):
            require_permit()
            app.state.release_ready = True
            try:
                await finish.wait()
            finally:
                app.state.release_ready = False

    async def serve():
        try:
            await admitted()
        finally:
            # The outer ASGI lifespan can outlive failed initialization.
            # Keep the revoked binding in place until actual ASGI shutdown.
            app.state.release_ready = False
            await lease.cleanup()

    task = asyncio.create_task(serve())
    app.state.release_task = task
    try:
        yield
    finally:
        finish.set()
        cancelled_here = False
        if not app.state.release_ready and not task.done() and not lease.stop.is_set():
            cancelled_here = task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not cancelled_here or asyncio.current_task().cancelling():
                raise
        finally:
            # A task cancelled before its first scheduling never enters serve.
            if not lease.stop.is_set():
                await lease.cleanup()
            if task.done():
                _current = None


class ReleaseMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and _current is None and _mode()[1]:
            # A server launched with --lifespan off has never passed admission.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                from starlette.responses import JSONResponse
                await JSONResponse({"status": "unavailable"}, status_code=503)(scope, receive, send)
            return
        if scope["type"] in ("http", "websocket") and _current is not None:
            state = scope["app"].state
            if not getattr(state, "release_ready", False) or not _current.valid():
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1013})
                    return
                from starlette.responses import JSONResponse
                if (scope["path"] == "/api/webhook/kie" and scope["method"] == "POST"
                        and "EVERYDAYAI_RELEASE_CALLBACKS" in os.environ
                        and not os.path.lexists(_current.path.with_name(
                            "preheat-" + str(_current.generation) + ".json"))):
                    from services.release_callback import defer_kie
                    response = await defer_kie(scope, receive)
                elif (scope["path"] == "/api/health" and scope["method"] == "GET"
                        and not state.release_task.done() and not _current.revoked.is_set()):
                    response = JSONResponse({"status": "ok", "maintenance": "paused"})
                else:
                    response = JSONResponse({"status": "unavailable"}, status_code=503)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
