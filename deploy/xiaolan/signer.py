"""Offline, network-free timer. Only a root-owned authorization can change the desired state."""

import base64
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

DAY = 86400000
CONFIG = Path("/etc/xiaolan-update")
PRIVATE = Path("/var/lib/xiaolan-signer")
OUT = Path("/var/lib/xiaolan-outbox")


def check(condition):
    if not condition:
        raise ValueError("XL signing policy rejected")


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(), mode)
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def payload(plan, now):
    generation, action = plan["generation"], plan["action"]
    check(type(generation) is int and 0 <= generation <= 2**53 - 1)
    check(
        action in ("initialize", "withdraw", "publish")
        and (generation == 0) == (action == "initialize")
    )
    data = dict(
        product="EverydayAi",
        channel="stable",
        status="withdrawn",
        approved=False,
        expiresAt=now + 3 * DAY,
    )
    fields = {"generation", "action"}
    if generation:
        fields.update(("version", "sha256"))
        version = plan["version"]
        check(
            re.fullmatch(
                r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version
            )
            and max(map(int, version.split("."))) <= 65535
            and re.fullmatch("[a-f0-9]{64}", plan["sha256"])
        )
    if action == "publish":
        fields.update(("publishedAt", "notes", "bytes"))
        check(type(plan["bytes"]) is int and 1 <= plan["bytes"] <= 2**31)
        check(type(plan["publishedAt"]) is int and 0 < plan["publishedAt"] <= now)
        check(
            isinstance(plan["notes"], str)
            and plan["notes"].strip()
            and len(plan["notes"]) <= 12000
        )
        data.update(
            status="published",
            approved=True,
            version=version,
            notes=plan["notes"],
            publishedAt=plan["publishedAt"],
            artifacts=[
                dict(
                    name=f"EverydayAi-{version}-win32-x64.exe",
                    sha256=plan["sha256"],
                    bytes=plan["bytes"],
                )
            ],
        )
    check(set(plan) == fields)
    return data


def issue(key, plan, now):
    data = payload(plan, now)
    raw = encode(data)
    envelope = dict(
        payload=base64.b64encode(raw).decode(),
        signature=base64.b64encode(key.sign(raw)).decode(),
    )
    check(len(encode(envelope)) <= 65536)
    proof = [
        "XL-01/approval/v1",
        plan["generation"],
        plan["action"],
        plan.get("version", ""),
        plan.get("sha256", ""),
        hashlib.sha256(raw).hexdigest(),
    ]
    return dict(
        envelope=envelope, receipt=base64.b64encode(key.sign(encode(proof))).decode()
    )


def maintain_active(key, plan, private, out, now):
    state = private / "last.json"
    old = json.loads(state.read_bytes()) if state.exists() else None
    generation = plan["generation"]
    payload(plan, now)
    if old:
        last = old["plan"]
        check(plan == last or generation == last["generation"] + 1)
        if plan != last and plan["action"] == "withdraw":
            check(
                last["action"] == "publish"
                and all(last[k] == plan[k] for k in ("version", "sha256"))
            )
        if plan != last and plan["action"] == "publish":
            check(
                tuple(map(int, plan["version"].split(".")))
                > tuple(old.get("maxVersion", []))
            )
    else:
        check(generation == 0)
    output = out / f"{generation}.json"
    if old and old["plan"] == plan and old["now"] + DAY > now and output.exists():
        check(now >= old["now"])
        if hashlib.sha256(output.read_bytes()).hexdigest() == old["digest"]:
            return
    packet = encode(issue(key, plan, now))
    highest = (
        list(map(int, plan["version"].split(".")))
        if plan["action"] == "publish"
        else old["maxVersion"]
        if old
        else []
    )
    atomic(
        state,
        encode(
            dict(
                plan=plan,
                now=now,
                maxVersion=highest,
                digest=hashlib.sha256(packet).hexdigest(),
            )
        ),
        0o600,
    )
    atomic(output, packet, 0o640)
    print("XL signed", generation, plan["action"], now + 3 * DAY, flush=True)


def tick(key, plan, private, out, now, pending=None):
    """Activate only with a separate protected acknowledgement of the staged plan."""
    state = private / "last.json"
    staged = private / "staged.json"
    generation = plan["generation"]
    previous = json.loads(state.read_bytes()) if state.exists() else None
    if previous and plan != previous["plan"]:
        check(staged.exists() and json.loads(staged.read_bytes()) == plan)
    maintain_active(key, plan, private, out, now)
    target = out / f"{generation + 1}.json"
    if generation:
        (out / f"{generation - 1}.json").unlink(missing_ok=True)
    try:
        if isinstance(pending, Path):
            pending = candidate_plan(pending)
        stage(key, plan, staged, target, state, now, pending)
    except Exception:
        target.unlink(missing_ok=True)
        staged.unlink(missing_ok=True)
        raise ValueError(
            "XL invalid pending authorization; active maintained"
        ) from None


def candidate_plan(path):
    if not path.exists():
        return None
    info = path.lstat()
    check(
        path.is_file()
        and not path.is_symlink()
        and info.st_uid == 0
        and not info.st_mode & 0o022
        and info.st_size <= 65536
    )
    return json.loads(path.read_bytes())


def stage(key, plan, staged, target, state, now, pending):
    generation = plan["generation"]
    if pending is None:
        target.unlink(missing_ok=True)
        staged.unlink(missing_ok=True)
        return
    if staged.exists() and json.loads(staged.read_bytes()) == pending:
        # A pending action is signed exactly once; no unconfirmed automatic extension.
        check(target.exists())
        return
    target.unlink(missing_ok=True)
    check(pending["generation"] == generation + 1)
    highest = json.loads(state.read_bytes())["maxVersion"]
    packet = issue(key, pending, now)
    if pending["action"] == "withdraw":
        check(
            plan["action"] == "publish"
            and all(plan[k] == pending[k] for k in ("version", "sha256"))
        )
    else:
        check(tuple(map(int, pending["version"].split("."))) > tuple(highest))
    atomic(staged, encode(pending), 0o600)
    atomic(target, encode(packet), 0o640)
    print("XL staged", generation + 1, pending["action"], now + 3 * DAY, flush=True)


def main():
    policy, secret = CONFIG / "authorization.json", PRIVATE / "signing.raw"
    for p in (CONFIG, policy, CONFIG / "public.pem"):
        check(
            not p.is_symlink() and p.stat().st_uid == 0 and not p.stat().st_mode & 0o022
        )
    for p in (PRIVATE, secret):
        check(
            not p.is_symlink()
            and p.stat().st_uid == os.getuid()
            and not p.stat().st_mode & 0o077
        )
    check(
        os.getuid() != 0
        and not OUT.is_symlink()
        and OUT.stat().st_uid == os.getuid()
        and not OUT.stat().st_mode & 0o027
    )
    with (PRIVATE / "timer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        key = Ed25519PrivateKey.from_private_bytes(secret.read_bytes())
        check(
            key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            == (CONFIG / "public.pem").read_bytes()
        )
        tick(
            key,
            json.loads(policy.read_bytes()),
            PRIVATE,
            OUT,
            time.time_ns() // 1000000,
            CONFIG / "pending.json",
        )


if __name__ == "__main__":
    main()
