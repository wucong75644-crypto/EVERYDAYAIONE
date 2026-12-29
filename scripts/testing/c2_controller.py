"""Isolated C2 rehearsal. No service units, release commands or production access."""
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy"))
import release_compatibility as c1


@dataclass(frozen=True)
class Lease:
    role: str
    version: str
    epoch: int


def image_digest(source):
    # Synthetic full build in the same manifest format as C1.artifact("full").
    entries = [("backend/worker.py", 420, c1.digest(source)),
               ("deploy/controller", 420, c1.file_digest(Path(__file__))),
               ("frontend/dist/index.html", 420, c1.digest(b"isolated"))]
    return c1.digest(c1.canonical(entries).encode())


class Controller:
    """The operator owns the directory, images, expected request and live observer.

    A process can only do one job. Holding the controller's flock in each child
    prevents a replacement manager from starting while an orphan drains.
    """
    def __init__(self, directory, environment, observe, image, timeout=5):
        self.lock = threading.RLock()
        self.environment = environment
        self.observe = observe
        self.image = image
        self.timeout = timeout
        self.active = None
        self.running = set()
        self.tickets = {}
        self.path = Path(directory)
        owner = self.path / "manager.lock"
        owner.touch(exist_ok=True)
        self.owner = owner.open("rb")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.journal = (self.path / "epochs").open("a+b", buffering=0)
            self.journal.seek(0)
            self.used = set()
            for line in self.journal:
                c1.require(re.fullmatch(rb"[0-9a-f]{64}\n", line))
                key = line.decode().strip()
                c1.require(key not in self.used)
                self.used.add(key)
        except BaseException:
            if hasattr(self, "journal"):
                self.journal.close()
            self.owner.close()
            raise

    def _check(self, request, record):
        c1.require(not self.journal.closed)
        c1.require(request["scope"] == "full" and request["environment"] == self.environment)
        c1.require(re.fullmatch("[a-f0-9]{64}", self.environment))
        version = request["target"]
        c1.require(re.fullmatch("[a-f0-9]{40}", version))
        source = self.image(version)
        c1.require(isinstance(source, bytes) and image_digest(source) == request["build"])
        live = self.observe()
        c1.require(live["environment"] == self.environment)
        c1.require(live["roles"] == {role: version for role in c1.ROLES})
        c1.require(live["lock"] == request["lock"])
        c1.require(all(live[k] == record[k] for k in c1.DIGESTS))
        c1.verify(request, record, int(time.time()))
        return source

    def _drain(self):
        self.active = None
        self.tickets.clear()
        for child in list(self.running):
            # Never terminate an uncertain operation or retry it automatically.
            child.wait(timeout=self.timeout)
            self.running.remove(child)

    def switch(self, request, evidence):
        with self.lock:
            self._drain()
            req, proof = json.loads(c1.canonical([request, evidence]))
            self._check(req, proof)
            key = req["lock"]
            c1.require(re.fullmatch("[0-9a-f]{64}", key) and key not in self.used)
            self.used.add(key)
            c1.require(self.journal.write((key + "\n").encode()) == 65)
            os.fsync(self.journal.fileno())
            self._check(req, proof)
            self.active = req, proof

    def _authorize(self, ticket):
        c1.require(self.active is not None)
        req, proof = self.active
        c1.require(ticket.epoch == len(self.used) and ticket.role in c1.ROLES
                   and ticket.version == req["target"])
        try:
            return self._check(req, proof)
        except BaseException:
            self.active = None
            raise

    def start(self, role, version):
        with self.lock:
            ticket = Lease(role, version, len(self.used))
            self._authorize(ticket)
            self.tickets[id(ticket)] = ticket
            return ticket

    def claim(self, ticket, payload):
        with self.lock:
            self.running = {p for p in self.running if p.poll() is None}
            c1.require(self.tickets.pop(id(ticket), None) is ticket and ticket is not None)
            source = self._authorize(ticket)
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-S", "-c", source, payload],
                env={}, cwd=self.path,
                pass_fds=(self.owner.fileno(),),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
            self.running.add(child)
            return child

    def close(self):
        with self.lock:
            self._drain()
            self.journal.close()
            self.owner.close()
