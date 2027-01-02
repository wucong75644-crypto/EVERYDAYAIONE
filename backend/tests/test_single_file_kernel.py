"""Single original, state isolation and cleanup. No network or production runtime."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib
import sys
import time
from unittest.mock import AsyncMock

import pytest

from services.file_resources import file_version, FileTargetError
from services.sandbox import single_file as sf, single_file_jail as jail
from services.sandbox.kernel_manager import KernelManager
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    (root / "unrelated.csv").write_bytes(b"private")
    (root / "data").mkdir()
    (root / "data/product.csv").write_bytes(b"value\n1\n2\n")
    boundary = ResourceAccessBoundary((ResourceRule(("read",), ("data/product.csv",)),),
                                      "test", True, time.time() + 60)
    monkeypatch.setattr(jail.tempfile, "tempdir", str(tmp_path))
    return sf.SingleFileKernel(boundary, root, hashlib.sha256(b"value\n1\n2\n").hexdigest(),
                               AsyncMock(return_value=True), AsyncMock(return_value=True),
                               file_version(root / "data/product.csv"))


@pytest.fixture
def manager(monkeypatch):
    instance = KernelManager()
    monkeypatch.setattr(sf, "get_kernel_manager", lambda: instance)
    monkeypatch.setattr(sf, "isolation_ready", lambda: True)
    return instance


@pytest.fixture
def staged_csv(manager, monkeypatch, tmp_path):
    """Simulate only the isolated process. Exercise real staging and operation claims."""
    from core.config import get_settings
    monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", True)
    monkeypatch.setattr(jail.tempfile, "tempdir", str(tmp_path))

    @asynccontextmanager
    async def worker(pool, run, limit, timeout, relative, digest):
        path = run / "input" / relative
        assert [f for f in (run / "input").rglob("*") if f.is_file()] == [path]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        yield path

    async def send(path, code, timeout, *, response_observer):
        assert code == f"print(pd.read_csv('{path.name}').to_string(index=False))"
        response_observer(dict(status="ok", request_id="r", code_sha256=hashlib.sha256(code.encode()).hexdigest()))
        return "ok", path.read_text(), []

    monkeypatch.setattr(sf, "isolated", worker)
    monkeypatch.setattr(manager, "_send_and_recv", send)


def test_single_file_copy_and_lease_recovery(kernel):
    with jail.private_run() as run:
        jail.stage(run, kernel.root, "data/product.csv", kernel.sha256, kernel.version)
        assert [p.relative_to(run / "input").as_posix()
                for p in (run / "input").rglob("*") if p.is_file()] == ["data/product.csv"]
        cmd = jail.command(run, 500, 30)
        assert str(kernel.root) not in repr(cmd) and "-B" not in cmd
        assert "--bindmount_ro" in cmd and "clone_newnet: true" in (run / "jail.cfg").read_text()
        dead = run.parent / "run-abandoned"
        dead.mkdir()
        jail.recover_abandoned()
        assert not dead.exists() and run.exists()
    assert not run.exists()


@pytest.mark.parametrize("change", ["version", "same_content", "symlink", "directory", "hardlink"])
def test_changed_file_or_alias_is_refused(kernel, change):
    target = kernel.root / "data/product.csv"
    if change == "version":
        target.write_bytes(b"new")
    elif change == "same_content":
        old = target.rename(kernel.root / "old.csv")
        target.write_bytes(old.read_bytes())
    elif change == "directory":
        target.parent.rename(kernel.root / "other")
        target.parent.symlink_to(kernel.root / "other", target_is_directory=True)
    else:
        other = target.rename(kernel.root / "other.csv")
        (target.symlink_to if change == "symlink" else target.hardlink_to)(other)
    with jail.private_run() as run, pytest.raises(FileTargetError):
        jail.stage(run, kernel.root, "data/product.csv", kernel.sha256, kernel.version)


@pytest.mark.asyncio
async def test_isolation_unavailable_does_not_start(kernel, monkeypatch):
    monkeypatch.setattr(jail.pool, "_NSJAIL_PATH", None)
    result = await kernel.execute("print(1)", "a")
    assert result.metadata["submission_state"] == "not_dispatched"
    kernel.claim.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["after_lock", "copy", "claim", "ready", "after_reply"])
async def test_revocation_windows(kernel, manager, monkeypatch, when):
    events = []

    @asynccontextmanager
    async def worker(*args):
        events.append("started")
        try:
            yield object()
        finally:
            events.append("stopped")

    async def send(worker, code, timeout, *, response_observer):
        events.append("sent")
        response_observer(dict(status="ok", request_id="r", code_sha256=hashlib.sha256(code.encode()).hexdigest()))
        return "ok", "suppressed", []

    kernel.verify.side_effect = [True] * ["after_lock", "copy", "claim", "ready", "after_reply"].index(when) + [False]
    monkeypatch.setattr(sf, "isolated", worker)
    monkeypatch.setattr(manager, "_send_and_recv", send)
    result = await kernel.execute("print(1)", "a")
    assert result.is_failure and "suppressed" not in result.summary
    assert not manager._reserved and not manager._isolated_runs
    assert not list(jail._private_root().iterdir())
    if when in ("after_lock", "copy"):
        kernel.claim.assert_not_called()
    if when in ("after_lock", "copy", "claim"):
        assert not events
    elif when == "ready":
        assert events == ["started", "stopped"]
    else:
        assert events == ["started", "sent", "stopped"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "revoke", "shutdown", "expiry", "lost"])
async def test_running_process_reaped(kernel, manager, monkeypatch, action):
    # Real process lifetime, synthetic IPC only. Never run model code outside nsjail.
    started = asyncio.Event()
    children = []
    create = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        import json
        ready = json.dumps(dict(id="__ready__", status="ok", mount=dict(
            network="isolated", path="data/product.csv", sha256=kernel.sha256)))
        command = f"import time;print({ready!r},flush=True);time.sleep(10)"
        child = await create(sys.executable, "-c", command, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(jail.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(jail, "_network_namespace", lambda: "host")
    async def send(*args, **kwargs):
        started.set()
        await asyncio.sleep(10)
    monkeypatch.setattr(manager, "_send_and_recv", send)
    if action == "expiry":
        kernel = replace(kernel, boundary=replace(kernel.boundary, expires_at=time.time() + 1))
    task = asyncio.create_task(kernel.execute("print(1)", "a"))
    await asyncio.wait_for(started.wait(), timeout=3)
    if action == "cancel":
        task.cancel()
    elif action == "shutdown":
        await manager.shutdown()
    elif action == "revoke":
        kernel.verify.return_value = False
    elif action == "lost":
        kernel.verify.side_effect = ConnectionError()
    if action in ("cancel", "shutdown"):
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await asyncio.wait_for(task, 3)
        assert result.metadata["submission_state"] == "uncertain"
    assert children[0].returncode is not None
    assert not manager._reserved and not list(jail._private_root().iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["text", "emit", "duplicate", "bad_receipt", "new_version"])
async def test_signed_operation_returns_text_only(kernel, manager, monkeypatch, mode):
    workers = []
    @asynccontextmanager
    async def worker(manager, run, *args):
        workers.append(run)
        yield object()

    async def send(worker, code, timeout, *, response_observer):
        digest = hashlib.sha256(code.encode()).hexdigest()
        response_observer(dict(status="ok", request_id="r",
                               code_sha256=digest if mode != "bad_receipt" else "0" * 64))
        return "ok", "three", [{"kind": "image"}] if mode == "emit" else []

    monkeypatch.setattr(sf, "isolated", worker)
    monkeypatch.setattr(manager, "_send_and_recv", send)
    if mode == "duplicate":
        kernel.claim.return_value = False
    if mode == "new_version":
        (kernel.root / "data/product.csv").write_bytes(b"v2")
    result = await kernel.execute("print(3)  # await, async for, async with", "a")
    if mode == "text":
        assert result.summary == "three" and result.metadata["code_execution"]["phase"] == "finished"
    else:
        assert result.is_failure and "three" not in result.summary
    if mode in ("duplicate", "new_version"):
        assert not workers
    assert not result.emit_payloads and not list(jail._private_root().iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,delimiter", [("csv", ","), ("tsv", "\t")])
async def test_staged_worker_is_one_shot_without_artifacts(kernel, suffix, delimiter):
    """Exercise worker imports and protocol with fixed synthetic input, no model or user code."""
    import json
    relative = "data/product." + suffix
    path = kernel.root / relative
    rows = [f'{i}{delimiter}"a,{i}\nb"' for i in range(1, 2004)]
    data = (f"value{delimiter}label\n" + "\n".join(rows)).encode()
    path.write_bytes(data)
    with jail.private_run() as run:
        jail.stage(run, kernel.root, relative, hashlib.sha256(data).hexdigest(), file_version(path))
        bootstrap = ("from services.sandbox.kernel_worker import kernel_main; "
                     "kernel_main('../input','','',mount_proof={'test':True})")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", bootstrap, cwd=run / "app",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env={"HOME":str(run), "PATH":"/usr/bin:/bin"})
        code = (f"print(open('{relative}').readline().strip())\n"
                f"df = pd.read_csv('{relative}', sep={delimiter!r}, nrows=None)\n"
                "print(len(df), df.value.sum(), df.label.iloc[-1])\n"
                f"chunks = pd.read_csv('{relative}', sep={delimiter!r}, chunksize=500)\n"
                "rows = total = 0\nfor part in chunks:\n    rows += len(part)\n    total += part.value.sum()\n"
                "print('streamed', rows, total, part.label.iloc[-1])")
        # This checks one-shot execution and cleanup, not pandas throughput.
        # Leave room for cold imports and scheduling on a loaded test host.
        request = json.dumps(dict(id="r", code=code, timeout=10)).encode() + b"\n"
        stdout, _ = await child.communicate(request * 2)
        assert child.returncode == 0
        ready, result = map(json.loads, stdout.splitlines())
        assert ready["mount"] == {"test": True}
        assert result["status"] == "ok", result
        assert f"value{delimiter}label" in result["stdout"]
        expected = f"2003 {sum(range(1, 2004))} a,2003\nb"
        assert f"\n{expected}\nstreamed {expected}" in result["stdout"]
        assert not result["emit_payloads"]


@pytest.mark.asyncio
async def test_actual_nsjail_when_installed(kernel, monkeypatch):
    manager = KernelManager(nsjail_cfg="enabled")
    monkeypatch.setattr(jail.pool, "_instance", manager)
    await manager.start()
    try:
        if not jail.isolation_ready():
            pytest.skip("Linux nsjail and the deployment Python runtime are required")
        result = await kernel.execute("print(open('data/product.csv').read())", "r")
        assert result.status == "success" and "value\n1\n2" in result.summary
        assert not list(jail._private_root().iterdir())
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_revocation_during_real_workspace_lock_wait(kernel, manager, monkeypatch):
    from services.workspace_coordination import workspace_lock
    held, release = asyncio.Event(), asyncio.Event()

    async def writer():
        async with workspace_lock(kernel.root, write=True):
            held.set()
            await release.wait()

    blocker = asyncio.create_task(writer())
    await held.wait()
    try:
        copier = AsyncMock()
        monkeypatch.setattr(sf, "stage", copier)
        task = asyncio.create_task(kernel.execute("print(1)", "op"))
        await asyncio.sleep(0.05)
        assert not task.done()
        kernel.verify.return_value = False
    finally:
        release.set()
        await blocker
    result = await task
    assert result.metadata["submission_state"] == "not_dispatched"
    kernel.claim.assert_not_called()
    copier.assert_not_called()


@pytest.mark.asyncio
async def test_revocation_during_copy_drains_reader(kernel, manager, monkeypatch):
    import threading
    stopped = threading.Event()

    def copy(run, root, relative, digest, version, stop):
        if stop.wait(3):
            stopped.set()

    monkeypatch.setattr(sf, "stage", copy)
    kernel.verify.side_effect = [True, False]
    result = await kernel.execute("print(1)", "op")
    assert result.is_failure and stopped.is_set()
    kernel.claim.assert_not_called()
    assert not list(jail._private_root().iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "extra", "extra_action", "no_deadline", "expired"])
async def test_inexact_binding_is_not_a_single_file(kernel, manager, scope):
    rule = kernel.boundary.rules[0]
    if scope == "all":
        rule = replace(rule, directories=(".",))
    if scope == "extra":
        rule = replace(rule, paths=("data/product.csv", "unrelated.csv"))
    if scope == "extra_action":
        rule = replace(rule, actions=("read", "list"))
    deadline = {"no_deadline": None, "expired": time.time() - 1}.get(scope, kernel.boundary.expires_at)
    kernel = replace(kernel, boundary=replace(kernel.boundary, rules=(rule,), expires_at=deadline))
    result = await kernel.execute("print(1)", "op")
    assert result.metadata["submission_state"] == "not_dispatched"
    kernel.claim.assert_not_called()


@pytest.mark.parametrize("ignore_term", [False, True])
async def test_stop_allows_supervisor_cleanup_before_group_kill(monkeypatch, ignore_term):
    import signal

    handler = "signal.SIG_IGN" if ignore_term else "lambda *_: sys.exit(0)"
    script = f"import signal,sys,time; signal.signal(signal.SIGTERM,{handler});print('ready',flush=True);time.sleep(10)"
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", script,
        stdout=asyncio.subprocess.PIPE, start_new_session=True)
    assert await child.stdout.readline() == b"ready\n"
    monkeypatch.setattr(jail, "_STOP_GRACE_SECONDS", .3)
    await asyncio.wait_for(jail._stop(child), timeout=3)
    assert child.returncode == (-signal.SIGKILL if ignore_term else 0)


@pytest.mark.asyncio
async def test_private_worker_error_fields_not_user_output(kernel, manager):
    import json
    from services.sandbox.kernel_manager import Kernel

    with jail.private_run() as run:
        jail.stage(run, kernel.root, 'data/product.csv', kernel.sha256, kernel.version)
        bootstrap = ("from services.sandbox.kernel_worker import kernel_main; "
                     "kernel_main('../input','','',mount_proof={'test':True})")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", bootstrap, cwd=run / "app",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env={"HOME":str(run), "PATH":"/usr/bin:/bin"})
        try:
            assert json.loads(await child.stdout.readline())["mount"] == {"test": True}
            captured = []
            code = 'print("ValueError line 99")\nvalues = {}\nprint(values["PRIVATE_SOURCE"])'
            result = await manager._send_and_recv(Kernel("isolated", child), code, 5,
                                                  response_observer=captured.append)
            assert result == ("error", "", [])
            assert captured[0]["private_error"] == {"category": "KeyError", "user_line": 3}
            assert "PRIVATE_SOURCE" not in str(captured)
        finally:
            await asyncio.wait_for(child.wait(), 5)


@pytest.mark.parametrize("patch", [
    {"category": "private"}, {"user_line": True}, {"user_line": 2},
    {"user_line": 0}, {"message": "private"},
])
def test_private_error_schema_fails_closed(patch):
    from services.sandbox.error_format import valid_private_error
    assert not valid_private_error({"category": "KeyError", "user_line": 1, **patch}, "x")
