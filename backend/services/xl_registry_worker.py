"""One unprivileged registry request, with a private handoff to the lock holder."""
import os
import shutil
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import HTTPException

from services.xl_local import read_exact, receive, send
from services.xl_signing import committed
from services.xl_update_protocol import require
from services.xl_updates import CHUNK, ReleaseStore

ROOT = Path("/var/lib/everydayai/xiaolan-updates")
CONFIG = Path("/etc/xiaolan-update")


class Handoff:
    pending = CONFIG / "pending.json"

    def __init__(self, control):
        self.control = control

    def resolve(self, store, plan):
        send(self.control, ["resolve", committed(store, plan)])
        require(receive(self.control) == "done", 503)

    def stage(self, plan):
        send(self.control, ["stage", plan])
        require(receive(self.control) == "done", 503)
        self.plan = plan

    def change(self, store, actor, version, action, form):
        self.plan = None
        try:
            store.transition(actor, version, action, form)
        finally:
            if self.plan is not None:
                self.resolve(store, self.plan)


def serve(client, control):
    op, actor, version, action, pending = receive(control)
    data, length = receive(client)
    require(type(length) is int and 0 <= length <= (CHUNK if op == "upload" else 0), 400)
    require(os.getuid() != 0 and ROOT.stat().st_uid == os.getuid(), 503)
    require((ROOT / "registry.sqlite").is_file(), 503)
    key = load_pem_public_key((CONFIG / "public.pem").read_bytes())
    require(isinstance(key, Ed25519PublicKey), 503)
    store = ReleaseStore(ROOT, key, outbox=Path("/var/lib/xiaolan-outbox"))
    handoff = Handoff(control)
    if pending is not None:
        handoff.resolve(store, pending)
    # The broker holds web.lock, so no local pending recovery can race this request.
    store.sync()
    store.signing = handoff
    if op == "history":
        result = store.history()
    elif op == "create":
        result = store.create(actor, version, data)
    elif op == "change":
        result = store.change(actor, version, action, SimpleNamespace(**data))
    elif op == "upload":
        name, sha, offset, total = data
        result = store.upload(actor, version, name, sha, offset, total, read_exact(client, length))
    elif op == "manifest":
        with store.transaction(False) as db:
            result = store.current(db)[0].decode()
    elif op == "download":
        stream, size = store.download(data)
        with stream:
            send(control, ["release", None])
            require(receive(control) == "done", 503)
            send(client, [200, size])
            with client.makefile("wb") as output:
                shutil.copyfileobj(stream, output, 1024 * 1024)
        return
    else:
        raise HTTPException(404)
    send(client, [200, result])


if __name__ == "__main__":
    with socket.socket(fileno=0) as client, socket.socket(fileno=int(sys.argv[1])) as control:
        client.settimeout(230)
        control.settimeout(210)
        try:
            serve(client, control)
        except HTTPException as exc:
            send(client, [exc.status_code, exc.detail])
