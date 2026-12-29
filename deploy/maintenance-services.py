"""Single-window service shutdown and readiness for the 410 database cutover."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from dotenv import dotenv_values
import psycopg

APP = Path("/var/www/everydayai")
LOCK = APP.with_suffix(".release-lock")
UNITS = Path("/etc/systemd/system")
CGROUP = Path("/sys/fs/cgroup/system.slice")
SERVICES = {"everydayai-backend.service": "api", "everydayai-sync.service": "sync",
            "everydayai-wecom.service": "wecom", "everydayai-conversation-actor.service": "actor"}


class CutoverError(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise CutoverError(reason)


def check_owner(token, commit):
    require(re.fullmatch("[A-Za-z0-9-]+", token) and re.fullmatch("[0-9a-f]{40}", commit)
            and (LOCK / "owner").read_text().strip() == token
            and (LOCK / "attempt").read_text().splitlines()[0] == f"commit={commit}",
            "release lock mismatch")


def systemctl(*args):
    return subprocess.check_output(["systemctl", *args], timeout=180, text=True)


def state(unit):
    props = systemctl("show", "--all", unit, "--property=LoadState,ActiveState,MainPID,ControlPID,"
                      "ControlGroup,InvocationID,NRestarts,DropInPaths,KillMode,Result")
    values = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
    require(values["LoadState"] == "loaded" and values["KillMode"] in ("mixed", "control-group"),
            f"invalid service definition {unit}")
    return values


def live(unit):
    props = state(unit)
    require(props["ActiveState"] == "active" and int(props["MainPID"]) > 0
            and props["ControlGroup"] == f"/system.slice/{unit}"
            and re.fullmatch("[a-f0-9]{32}", props["InvocationID"]),
            f"not running {unit}")
    return props["InvocationID"], props["MainPID"], int(props["NRestarts"])


def healthy():
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=3)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        data = json.loads(response.read())
        return (response.status == 200 and data.get("status") == "ok"
                and data.get("service") == "EVERYDAYAI API" and "maintenance" not in data)
    except (http.client.HTTPException, OSError, ValueError):
        return False
    finally:
        conn.close()


def check_connections(*, stopped):
    dsn = dotenv_values(APP / "backend/.env")["DATABASE_URL"]
    identity = json.loads((APP / ".production-database-identity.json").read_text())
    with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only=on")
        conn.execute("SET statement_timeout='5s'")
        row = conn.execute("SELECT current_database(), oid, current_user, session_user "
                           "FROM pg_database WHERE datname=current_database()").fetchone()
        require(row == (identity["database"], identity["database_oid"], "everydayai", "everydayai"),
                "database identity mismatch")
        for _ in range(20):
            idle = conn.execute("""
                SELECT NOT EXISTS (SELECT FROM pg_stat_activity
                  WHERE datname=current_database() AND usename=session_user AND pid<>pg_backend_pid()
                    AND (%s OR state IS DISTINCT FROM 'idle' OR xact_start IS NOT NULL))
            """, (stopped,)).fetchone()[0]
            if idle:
                return
            time.sleep(.5)
        raise CutoverError("business sessions remain" if stopped else "database busy")


def guard(unit):
    return UNITS / f"{unit}.d/zzzz-everydayai-cutover.conf"


def body(unit, token):
    # A persistent systemd condition survives reboot and does not hide the unit
    # definition, including its Skill storage permissions, during configuration.
    return f"# {hashlib.sha256(token.encode()).hexdigest()}\n[Unit]\nConditionPathExists=!{guard(unit)}\n"


def disable_start(token):
    for unit in SERVICES:
        path = guard(unit)
        path.parent.mkdir(exist_ok=True)
        require(not path.parent.is_symlink(), "unexpected drop-in directory")
        with path.open("x") as stream:
            stream.write(body(unit, token))
    systemctl("daemon-reload")
    for unit in SERVICES:
        require(str(guard(unit)) in state(unit)["DropInPaths"].split(), f"guard not loaded {unit}")


def stopped(token):
    for unit in SERVICES:
        props = state(unit)
        path = guard(unit)
        require(not path.is_symlink() and path.read_text() == body(unit, token)
                and str(path) in props["DropInPaths"].split(), f"wrong restart guard {unit}")
        require((props["ActiveState"], props["Result"]) in {("inactive", "success"), ("failed", "timeout")}
                and props["ControlPID"] == props["MainPID"] == "0"
                and props["ControlGroup"] in ("", f"/system.slice/{unit}"), f"stop failed {unit}")
        group = CGROUP / unit
        if group.exists():
            require("populated 0" in (group / "cgroup.events").read_text().splitlines(),
                    f"service processes remain {unit}")
    check_connections(stopped=True)


def pools_ready(unit, invocation):
    logs = subprocess.check_output(["journalctl", "--no-pager", "-o", "cat", f"_SYSTEMD_UNIT={unit}",
                                    f"_SYSTEMD_INVOCATION_ID={invocation}"], timeout=10,
                                   text=True, errors="replace")
    role = SERVICES[unit]
    if role == "api":
        require(not re.search("ErpSyncOrchestrator started|kuaimai_external_sync_loop started", logs),
                "ERP sync running in API")
    ready = set(re.findall(rf"^RELEASE_POOLS_READY role={role} pid=([1-9][0-9]*)$", logs, re.M))
    processes = set((CGROUP / unit / "cgroup.procs").read_text().split())
    return len(ready & processes) == (2 if role == "api" else 1)


def start(token, commit):
    stopped(token)
    check_owner(token, commit)
    for unit in SERVICES:
        guard(unit).unlink()

    def interrupted(*_):
        raise CutoverError("start interrupted")

    signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        systemctl("daemon-reload")
        systemctl("start", *SERVICES)
        initial = {unit: live(unit) for unit in SERVICES}
        require(all(restarts == 0 for _, _, restarts in initial.values()), "restart during startup")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if healthy() and all(pools_ready(unit, v[0]) for unit, v in initial.items()):
                time.sleep(5)
                require(healthy() and all(pools_ready(unit, v[0]) for unit, v in initial.items())
                        and initial == {unit: live(unit) for unit in SERVICES}, "unstable services")
                check_owner(token, commit)
                return
            time.sleep(2)
        raise CutoverError("health or pool readiness timeout")
    except BaseException:
        check_owner(token, commit)
        try:
            disable_start(token)
        finally:
            systemctl("stop", *SERVICES)
        stopped(token)
        raise


def main(action, token, commit):
    check_owner(token, commit)
    if action in ("preflight", "stop"):
        require((CGROUP.parent / "cgroup.controllers").is_file(), "requires unified cgroups")
        for unit in SERVICES:
            live(unit)
            require(not os.path.lexists(guard(unit)) and not guard(unit).parent.is_symlink(),
                    f"existing guard {unit}")
        require(healthy(), "old API not healthy")
        check_connections(stopped=False)
        if action == "stop":
            check_owner(token, commit)
            disable_start(token)
            systemctl("stop", *SERVICES)
            stopped(token)
    elif action == "stopped":
        stopped(token)
    elif action == "start":
        start(token, commit)
    else:
        raise CutoverError("unknown phase")
    print(f"CUTOVER_SERVICES phase={action} status=verified")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as exc:
        reason = str(exc) if isinstance(exc, CutoverError) else type(exc).__name__
        raise SystemExit(f"CUTOVER_SERVICES failed {reason}") from None
