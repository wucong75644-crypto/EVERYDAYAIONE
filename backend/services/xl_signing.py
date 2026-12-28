"""Bridge owner-confirmed database transitions to a local systemd oneshot.
The web process never loads the private key. Website root remains trusted.
"""

import fcntl
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager

from fastapi import HTTPException

from services.xl_update_protocol import compact, require


def start_signer():
    subprocess.run(
        ["/usr/bin/systemctl", "start", "xiaolan-signer.service"],
        timeout=65,
        check=True,
        capture_output=True,
    )


class LocalSigning:
    def __init__(self, config, start=start_signer, timer_lock=None):
        self.timer_lock = timer_lock or config / "timer.lock"
        self.config = config
        self.pending = config / "pending.json"
        self.active = config / "authorization.json"
        self.start = start

    @contextmanager
    def locked(self, wait=True):
        with (self.config / "web.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            except (OSError, ValueError, subprocess.SubprocessError):
                raise HTTPException(503, "signer_unavailable") from None

    @contextmanager
    def handoff(self):
        # Never create signer-owned files as root. Release before starting the oneshot.
        with self.timer_lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
            fd = os.open(self.config, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def recover(self, store):
        # Reconcile a process death between the SQLite commit and atomic hand-off.
        if not self.pending.exists():
            return
        plan = json.loads(self.pending.read_bytes())
        with self.handoff(), store.transaction(False) as db:
            generation = store.generation(db)
            if generation == plan["generation"]:
                proof = db.execute(
                    "SELECT * FROM approvals WHERE generation=?", (generation,)
                ).fetchone()
                require(
                    tuple(proof)
                    == (generation, plan["action"], plan["version"], plan["sha256"]),
                    503,
                )
                if plan["action"] == "publish":
                    row = store.find(db, plan["version"])
                    require(
                        row["status"] == "published"
                        and all(
                            plan[k] == row[k] for k in ("notes", "bytes", "publishedAt")
                        ),
                        503,
                    )
                os.replace(self.pending, self.active)
            else:
                require(generation + 1 == plan["generation"], 503)
                self.pending.unlink()
        self.start()

    def stage(self, plan):
        with tempfile.NamedTemporaryFile(dir=self.config, delete=False) as tmp:
            tmp.write(compact(plan))
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.fsync(tmp.fileno())
        with self.handoff():
            os.replace(tmp.name, self.pending)
        self.start()

    def change(self, store, actor, version, action, form):
        with self.locked():
            self.recover(store)
            try:
                store.transition(actor, version, action, form)
            except Exception:
                self.recover(store)
                raise
            self.recover(store)
