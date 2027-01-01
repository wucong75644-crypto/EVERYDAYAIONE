"""Linux-only isolated kernel. There is deliberately no native Python fallback."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
from contextlib import asynccontextmanager, contextmanager, ExitStack
from pathlib import Path
import shutil
import signal
import stat
import sys
import tempfile

from services.workspace_coordination import drain_file_task
from . import kernel_manager as pool

_VENV = Path("/var/www/everydayai/backend/venv")
_MODULES = ("single_file_worker", "kernel_worker", "sandbox_worker", "sandbox_constants",
            "validators", "error_format", "scoped_os", "input_checks", "csv_chunks")


def _network_namespace():
    return os.readlink("/proc/self/ns/net")


def isolation_ready():
    manager = pool.get_kernel_manager()
    return bool(sys.platform == "linux" and pool._NSJAIL_PATH and manager
                and manager._started and manager._pdeathsig_fn and manager._nsjail_cfg
                and (_VENV / "bin/python3").is_file())


def _private_root():
    root = Path(tempfile.gettempdir()) / f"everydayai-single-{os.geteuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError
    return root


@contextmanager
def _directory_lock(path, *, wait=False):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def _reap(root):
    for entry in root.glob("run-*"):
        try:
            with _directory_lock(entry):
                shutil.rmtree(entry)
        except (BlockingIOError, FileNotFoundError):
            continue


def recover_abandoned():
    root = _private_root()
    with _directory_lock(root, wait=True):
        _reap(root)


@contextmanager
def private_run():
    """Coordinate orphan collection across workers without deleting other live runs."""
    root = _private_root()
    with ExitStack() as stack:
        with _directory_lock(root, wait=True):
            _reap(root)
            run = Path(tempfile.mkdtemp(dir=root, prefix="run-"))
            stack.enter_context(_directory_lock(run))
            # Keep the lease while removing the directory to exclude other reapers.
            stack.callback(shutil.rmtree, run)
        yield run


def stage(run, root, relative, digest, version, stop=None):
    """Recheck the signed original while staging. Never mount its derivatives."""
    from services.agent.original_file_analysis import read_original
    data = read_original(root, relative, version, expected_digest=digest)
    if stop is not None and stop.is_set():
        raise PermissionError
    target = run / "input" / relative
    target.parent.mkdir(parents=True)
    with target.open("xb") as writer:
        writer.write(data)
    # No backend tree, app settings, host staging, conversation or Skill mounts.
    modules = run / "app/services/sandbox"
    modules.mkdir(parents=True)
    for directory in (modules.parent, modules):
        (directory / "__init__.py").touch()
    for name in _MODULES:
        shutil.copyfile(Path(__file__).with_name(name + ".py"), modules / (name + ".py"))


def command(run, max_chars, timeout):
    cfg = run / "jail.cfg"
    cfg.write_text(f'''name: "single-file"
mode: ONCE
time_limit: {int(timeout) + 20}
clone_newnet: true
clone_newpid: true
clone_newns: true
detect_cgroupv2: true
cgroup_mem_max: 4294967296
cgroup_pids_max: 128
cgroup_cpu_ms_per_sec: 800
rlimit_as_type: HARD
rlimit_fsize: 1
rlimit_nofile: 256
envar: "HOME=/tmp"
envar: "LANG=C.UTF-8"
envar: "PATH=/venv/bin:/usr/bin:/bin"
envar: "PYTHONDONTWRITEBYTECODE=1"
mount {{ dst: "/tmp" fstype: "tmpfs" rw: true options: "size=256m" }}
mount {{ dst: "/proc" fstype: "proc" rw: false }}
''')
    args = [pool._NSJAIL_PATH, "--config", str(cfg)]
    for path in ("/usr", "/lib", "/lib64", "/etc/alternatives"):
        if Path(path).exists():
            args.extend(["--bindmount_ro", path])
    for src, dest in ((_VENV, "/venv"), (run / "app", "/app"), (run / "input", "/workspace")):
        args.extend(["--bindmount_ro", f"{src}:{dest}"])
    return [*args, "--cwd", "/app", "--", "/venv/bin/python3", "-u", "-m",
            "services.sandbox.single_file_worker", str(max_chars)]


_STOP_GRACE_SECONDS = 2.0


async def _stop(process):
    # Let nsjail reap its worker and remove its cgroup before it exits.
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    drain = asyncio.create_task(process.communicate())
    try:
        await asyncio.wait_for(asyncio.shield(drain), timeout=_STOP_GRACE_SECONDS)
    except asyncio.TimeoutError:
        # Only target the live leader of the private session created below.
        if process.returncode is None:
            try:
                if process.pid > 1 and os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
        await drain


@asynccontextmanager
async def isolated(manager, run, max_chars, timeout, relative, digest):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *command(run, max_chars, timeout), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=10 * 1024 * 1024, start_new_session=True,
        env={"PATH": "/usr/bin:/bin"}, preexec_fn=manager._pdeathsig_fn))
    try:
        proc = await asyncio.shield(spawn)
        ready = json.loads(await asyncio.wait_for(proc.stdout.readline(), manager.READY_TIMEOUT))
        proof = ready.get("mount", {})
        if (ready.get("id") != "__ready__" or ready.get("status") != "ok"
                or proof.get("path") != relative or proof.get("sha256") != digest
                or not proof.get("network") or proof["network"] == _network_namespace()):
            raise PermissionError
        yield pool.Kernel(run.name, proc)
    finally:
        await drain_file_task(spawn)
        if not spawn.cancelled() and spawn.exception() is None:
            cleanup = asyncio.create_task(_stop(spawn.result()))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await drain_file_task(cleanup)
                raise
