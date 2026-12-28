"""Signed XL updates over ASGI: isolated files, synthetic data, ephemeral offline signer.

Only the authenticated account and its website role lookup are substitutes.
The server receives a public key, never the test signing key.
"""

import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from api.deps import get_current_user_id, get_db
from api.routes.xl_updates import bound_owner, get_store, router
from services.xl_updates import ReleaseStore

ADMIN = "/api/admin/xiaolan/releases"
RENEW = "/api/xiaolan/renew"
ROOT = "/xiaolan/releases/"
INDEX = ROOT + "stable.json"
V = "1.10.0"
NOTES = "小蓝更新\n改进扫码体验"
DATA = b"abc\x00\xffxyz"
SHA = hashlib.sha256(DATA).hexdigest()
NOW = 1_798_506_000_000
DAY = 86_400_000
OTHER, REVIEWER, OWNER, MEMBER = [
    f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 5)
]


EDITOR = OWNER


def name(version=V):
    return f"EverydayAi-{version}-win32-x64.exe"


def account(uid):
    return {"X-Test-Account": uid}


def resolve_actor(request: Request):
    actor = request.headers.get("X-Test-Account")
    if not actor:
        raise HTTPException(401)
    return actor


def fake_users():
    db = Mock()

    def lookup(field, uid):
        assert field == "id"
        query = Mock()
        role = "super_admin" if uid in (OTHER, REVIEWER, OWNER) else "user"
        query.maybe_single.return_value.execute.return_value.data = {
            "id": uid,
            "role": role,
            "status": "active",
        }
        return query

    db.table.return_value.select.return_value.eq.side_effect = lookup
    return db


def ok(response):
    assert 200 <= response.status_code < 300, response.status_code


def refused(response):
    assert 400 <= response.status_code < 500 or response.status_code == 503


def withdrawn(expiry=NOW + 3 * DAY):
    return dict(
        product="EverydayAi",
        channel="stable",
        status="withdrawn",
        approved=False,
        expiresAt=expiry,
    )


def published(version=V, **changes):
    return (
        dict(
            product="EverydayAi",
            channel="stable",
            status="published",
            approved=True,
            version=version,
            notes=NOTES,
            publishedAt=NOW,
            expiresAt=NOW + 3 * DAY,
            artifacts=[dict(name=name(version), sha256=SHA, bytes=len(DATA))],
        )
        | changes
    )


def sign(key, data):
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    return dict(
        payload=base64.b64encode(raw).decode(),
        signature=base64.b64encode(key.sign(raw)).decode(),
    )


class Site:
    def __init__(self, root):
        self.root = root
        self.now = NOW
        self.signer = Ed25519PrivateKey.generate()
        self.restart()
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides.update(
            {
                get_store: lambda: self.store,
                bound_owner: lambda: OWNER,
                get_current_user_id: resolve_actor,
                get_db: fake_users,
            }
        )
        self.http = TestClient(app, follow_redirects=False)

    def restart(self, configured=True):
        public = self.signer.public_key() if configured else None
        self.store = ReleaseStore(self.root, public, clock=lambda: self.now)

    def read(self):
        result = self.http.get(INDEX)
        assert result.status_code == 200 and len(result.content) <= 65536
        assert (
            result.headers["content-type"].lower().replace(" ", "")
            == "application/json;charset=utf-8"
        )
        assert result.headers["cache-control"] == "no-store"
        envelope = result.json()
        assert set(envelope) == {"payload", "signature"}
        raw, sig = [
            base64.b64decode(envelope[k], validate=True)
            for k in ("payload", "signature")
        ]
        self.signer.public_key().verify(sig, raw)
        return json.loads(raw.decode("utf-8"))

    def deliver(self, doc, generation, action, version, sha):
        packet = sign(self.signer, doc)
        raw = base64.b64decode(packet["payload"])
        proof = [
            "XL-01/approval/v1",
            generation,
            action,
            version,
            sha,
            hashlib.sha256(raw).hexdigest(),
        ]
        receipt = sign(self.signer, proof)["signature"]
        out = self.store.outbox
        out.mkdir(exist_ok=True)
        (out / f"{generation}.json").write_text(
            json.dumps(dict(envelope=packet, receipt=receipt))
        )

    def renew(self, doc):
        with self.store.transaction(False) as db:
            row = db.execute(
                "SELECT * FROM approvals ORDER BY generation DESC LIMIT 1"
            ).fetchone()
        self.deliver(doc, *(tuple(row) if row else (0, "initialize", "", "")))
        try:
            changed = self.store.refresh()
        except HTTPException as exc:
            return SimpleNamespace(status_code=exc.status_code, is_success=False)
        return SimpleNamespace(status_code=200 if changed else 409, is_success=changed)

    def create(self, version=V, notes=NOTES):
        return self.http.post(
            ADMIN, json=dict(version=version, notes=notes), headers=account(EDITOR)
        )

    def chunk(self, data=DATA, offset=0, version=V, **changes):
        headers = account(EDITOR) | {
            "X-Filename": name(version),
            "X-Sha256": SHA,
            "X-Offset": str(offset),
            "X-Total-Bytes": str(len(DATA)),
        }
        return self.http.put(
            f"{ADMIN}/{version}/upload", content=data, headers=headers | changes
        )

    def step(self, action, uid=OWNER, version=V, **body):
        return self.http.post(
            f"{ADMIN}/{version}/{action}", headers=account(uid), json=body
        )

    def prepare(self, version=V):
        ok(self.create(version))
        ok(self.chunk(version=version))
        ok(self.step("submit", EDITOR, version))
        ok(self.step("approve", OWNER, version, sha256=SHA))

    def publish(self, doc=None, version=V):
        with self.store.transaction(False) as db:
            gen = self.store.generation(db) + 1
        self.deliver(doc or published(version), gen, "publish", version, SHA)
        try:
            return self.step("publish", version=version)
        finally:
            (self.store.outbox / f"{gen}.json").unlink(missing_ok=True)

    def withdraw(self):
        self.deliver(withdrawn(), 2, "withdraw", V, SHA)
        return self.step("withdraw", reason="暂停升级")


@pytest.fixture
def site(tmp_path):
    instance = Site(tmp_path / "update-store")
    with instance.http:
        yield instance


def test_trust_anchor_and_initial_withdrawal(site):
    site.restart(configured=False)
    assert site.http.get(INDEX).status_code == 503
    refused(site.renew(withdrawn()))
    site.restart()
    refused(site.http.get(INDEX))
    refused(site.renew(published()))
    refused(site.http.put(RENEW, json=sign(Ed25519PrivateKey.generate(), withdrawn())))
    ok(site.renew(withdrawn()))
    assert site.read() == withdrawn()
    refused(site.http.get(ROOT + name()))


def test_partial_upload_restart_approval_and_public_download(site):
    ok(site.renew(withdrawn()))
    ok(site.create())
    ok(site.chunk(DATA[:3]))
    site.restart()
    partial = site.http.get(ADMIN, headers=account(EDITOR)).json()["versions"][0]
    assert partial["uploadedBytes"] == 3 and partial["status"] == "uploading"
    assert partial["bytes"] == len(DATA) and partial["sha256"] == SHA
    refused(site.step("submit", EDITOR))
    refused(site.http.get(ROOT + name()))
    assert site.read() == withdrawn()
    ok(site.chunk(DATA[3:], 3))
    refused(site.chunk())
    ok(site.step("submit", EDITOR))
    refused(site.step("edit", EDITOR, notes="已变更"))
    refused(site.step("approve", REVIEWER, sha256=SHA))
    refused(site.step("approve", OWNER, sha256="0" * 64))
    refused(site.publish())
    ok(site.step("approve", OWNER, sha256=SHA))
    refused(site.step("publish"))
    assert site.read() == withdrawn()
    refused(site.http.get(ROOT + name()))
    ok(site.publish())
    site.restart()
    assert site.read() == published()
    response = site.http.get(ROOT + name())
    assert response.status_code == 200 and response.content == DATA
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == str(len(DATA))
    assert response.headers["content-disposition"] == f'attachment; filename="{name()}"'
    assert (
        "content-encoding" not in response.headers
        and "location" not in response.headers
    )
    refused(site.create())
    refused(site.chunk())
    refused(site.http.get(ROOT + name("1.10.1")))
    record = site.http.get(ADMIN, headers=account(OWNER)).json()
    assert (
        record["audit"]
        and record["versions"]
        and record["expiresAt"] == published()["expiresAt"]
    )
    assert record["channel"] == "published"
    row = record["versions"][0]
    assert row["submittedBy"] == EDITOR and row["approvedBy"] == OWNER
    assert row["status"] == "published" and row["publishedAt"] == NOW
    assert any(
        event["actor"] == OWNER and event["action"] == "publish"
        for event in record["audit"]
    )


def test_signed_changes_require_website_privileges(site):
    ok(site.renew(withdrawn()))
    site.prepare()
    assert site.http.get(ADMIN).status_code == 401
    assert site.http.get(ADMIN, headers=account(MEMBER)).status_code == 403
    envelope = sign(site.signer, published())
    assert site.step("publish", MEMBER, envelope=envelope).status_code == 403
    refused(site.renew(published(expiresAt=NOW + 4 * DAY)))
    assert site.read() == withdrawn()
    ok(site.publish())
    refused(site.step("withdraw", reason="暂停升级"))
    refused(
        site.step("withdraw", reason="   ", envelope=sign(site.signer, withdrawn()))
    )
    refused(site.renew(withdrawn(NOW + 4 * DAY)))
    assert site.read() == published()


@pytest.mark.parametrize(
    "fields",
    [
        {"X-Filename": name("1.9.0")},
        {"X-Filename": name().lower()},
        {"X-Filename": "EverydayAi-1.10.0-darwin-arm64.pkg"},
        {"X-Offset": "1"},
        {"X-Total-Bytes": "0"},
        {"X-Total-Bytes": str(2**31 + 1)},
        {"X-Total-Bytes": "1"},
        {"X-Sha256": "0" * 64},
    ],
)
def test_rejected_upload_allows_clean_retry(site, fields):
    ok(site.create())
    refused(site.chunk(**fields))
    refused(site.step("submit", EDITOR))
    ok(site.chunk())


def test_chunk_limit_and_metadata_continuity(site):
    ok(site.create())
    chunk = b"x" * (8 * 1024 * 1024 + 1)
    refused(
        site.chunk(
            chunk,
            **{
                "X-Total-Bytes": str(len(chunk)),
                "X-Sha256": hashlib.sha256(chunk).hexdigest(),
            },
        )
    )
    ok(site.chunk(DATA[:2]))
    refused(site.chunk(DATA[2:], offset=3))
    refused(site.chunk(DATA[2:], offset=2, **{"X-Total-Bytes": "9"}))
    refused(site.chunk(DATA[2:], offset=2, **{"X-Sha256": "0" * 64}))
    ok(site.chunk(DATA[2:], offset=2))


@pytest.mark.parametrize(
    "changed",
    [
        {"approved": 1},
        {"approved": False},
        {"channel": "beta"},
        {"product": "other"},
        {"notes": "未审批说明"},
        {"publishedAt": NOW + 1},
        {"expiresAt": NOW + 7 * DAY + 1},
        {"expiresAt": NOW},
        {"artifacts": []},
        {"artifacts": published()["artifacts"] * 2},
        {"artifacts": [dict(name=name(), sha256="f" * 64, bytes=len(DATA))]},
        {"artifacts": [dict(name=name(), sha256=SHA, bytes=1)]},
    ],
)
def test_publish_binds_signed_data_to_reviewed_candidate(site, changed):
    ok(site.renew(withdrawn()))
    site.prepare()
    refused(site.publish(published(**changed)))
    assert site.read() == withdrawn()
    ok(site.publish())


def test_renew_only_same_release_and_expiry_fail_closed(site):
    ok(site.renew(withdrawn()))
    site.prepare()
    ok(site.publish())
    later = NOW + 4 * DAY
    refused(site.renew(published(expiresAt=later, publishedAt=NOW - 1)))
    refused(site.renew(published(expiresAt=later, notes="另一个版本")))
    refused(site.renew(published(expiresAt=NOW + DAY)))
    refused(site.renew(published(expiresAt=NOW + 8 * DAY)))
    ok(site.renew(published(expiresAt=later)))
    assert site.read() == published(expiresAt=later)
    site.now = later
    assert site.http.get(INDEX).status_code == 503
    refused(site.http.get(ROOT + name()))
    ok(site.renew(published(expiresAt=later + DAY)))
    assert site.read() == published(expiresAt=later + DAY)


def test_renew_racing_with_withdrawal(site):
    ok(site.renew(withdrawn()))
    site.prepare()
    ok(site.publish())
    gate = Barrier(2, timeout=10)

    def extend():
        gate.wait()
        return site.renew(published(expiresAt=NOW + 4 * DAY))

    with ThreadPoolExecutor(max_workers=1) as pool:
        renewing = pool.submit(extend)
        gate.wait()
        ok(site.withdraw())
        result = renewing.result(timeout=15)
        if not result.is_success:
            refused(result)
    site.restart()
    assert site.read() == withdrawn()
    refused(site.renew(published(expiresAt=NOW + 5 * DAY)))
    refused(site.http.get(ROOT + name()))
    ok(site.renew(withdrawn(NOW + 4 * DAY)))
    assert site.read() == withdrawn(NOW + 4 * DAY)
    site.prepare("1.10.1")
    ok(site.publish(version="1.10.1"))
    assert site.read() == published("1.10.1")


def test_publish_signature_failure_does_not_replace_earlier_version(site):
    ok(site.renew(withdrawn()))
    site.prepare()
    ok(site.publish())
    version = "1.11.0"
    site.prepare(version)
    mismatched = sign(site.signer, published(version))
    mismatched["payload"] = sign(site.signer, published(version, expiresAt=NOW + DAY))[
        "payload"
    ]
    refused(site.step("publish", version=version, envelope=mismatched))
    assert site.read() == published()
    assert site.http.get(ROOT + name()).content == DATA
    refused(site.http.get(ROOT + name(version)))
    ok(site.publish(version=version))
    assert site.read() == published(version)
    refused(site.http.get(ROOT + name()))


def test_frontend_chunk_boundary_and_restart(site):
    ok(site.create())
    block = b"x" * (8 * 1024 * 1024)
    total = len(block) + len(DATA)
    headers = {
        "X-Total-Bytes": str(total),
        "X-Sha256": hashlib.sha256(block + DATA).hexdigest(),
    }
    ok(site.chunk(block, **headers))
    site.restart()
    ok(site.chunk(DATA, offset=len(block), **headers))
    record = site.http.get(ADMIN, headers=account(EDITOR)).json()["versions"][0]
    assert record["bytes"] == record["uploadedBytes"] == total
    assert record["status"] == "uploaded" and record["sha256"] == headers["X-Sha256"]


@pytest.mark.parametrize(
    "version", ["0.1", "1.01.0", "1.10.0-beta", "1.10.65536", "v1.10.0"]
)
def test_invalid_version_not_registered(site, version):
    refused(site.create(version))
    assert site.http.get(ADMIN, headers=account(EDITOR)).json()["versions"] == []


def test_isolated_pin_bootstrap_and_reopen(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from api.routes import xl_updates
    from pathlib import Path
    import importlib.util

    signer = Ed25519PrivateKey.generate()
    root = tmp_path / "isolated"
    pub = tmp_path / "public.pem"
    private = tmp_path / "private"
    out = tmp_path / "out"
    private.mkdir()
    out.mkdir()
    spec = importlib.util.spec_from_file_location(
        "isolated_signer",
        Path(__file__).resolve().parents[2] / "deploy/xiaolan/signer.py",
    )
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    monkeypatch.setattr(xl_updates, "CONFIG", tmp_path)
    (tmp_path / "owner").write_text(OWNER)
    monkeypatch.setattr(xl_updates, "ROOT", root)
    monkeypatch.setattr(xl_updates, "PUBLIC_KEY", pub)
    monkeypatch.setattr(xl_updates, "OUTBOX", out)
    monkeypatch.setattr(xl_updates, "get_settings", lambda: Mock(is_production=True))
    monkeypatch.setattr(
        xl_updates,
        "ReleaseStore",
        lambda path, key, outbox: ReleaseStore(
            path, key, clock=lambda: NOW, outbox=outbox
        ),
    )
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get(INDEX).status_code == 503
        refused(client.put(RENEW, json=sign(signer, withdrawn())))
        plan = dict(generation=0, action="initialize")
        service.tick(signer, plan, private, out, NOW)
        assert client.get(INDEX).status_code == 503
        pub.write_bytes(
            signer.public_key().public_bytes(
                Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
            )
        )
        assert client.get(INDEX).json() == sign(signer, withdrawn())
        service.tick(signer, plan, private, out, NOW + DAY)
        xl_updates.configured_store.cache_clear()
        assert client.get(INDEX).json() == sign(signer, withdrawn(NOW + 4 * DAY))


def test_receipt_bound_to_target_and_generation(site):
    ok(site.renew(withdrawn()))
    site.prepare()
    ok(site.publish())
    for action, version, sha in [
        ("initialize", "", ""),
        ("withdraw", "0.1.0", SHA),
        ("withdraw", V, "0" * 64),
    ]:
        site.deliver(withdrawn(), 2, action, version, sha)
        refused(site.step("withdraw", reason="x"))
        assert site.read() == published()
    (site.store.outbox / "2.json").write_bytes(
        (site.store.outbox / "0.json").read_bytes()
    )
    refused(site.step("withdraw", reason="x"))
    ok(site.withdraw())
    assert site.read() == withdrawn()


@pytest.mark.parametrize(
    "replacement", [None, b"x", b"X" * len(DATA)], ids=["missing", "short", "digest"]
)
def test_file_failure_preserves_previous_release(site, replacement):
    ok(site.renew(withdrawn()))
    site.prepare()
    ok(site.publish())
    next_version = "1.10.1"
    site.prepare(next_version)
    candidate = site.root / "files" / name(next_version)
    assert candidate.read_bytes() == DATA
    if replacement is None:
        candidate.unlink()
    else:
        candidate.write_bytes(replacement)
    refused(site.publish(version=next_version))
    assert site.read() == published()
    assert site.http.get(ROOT + name()).content == DATA
    refused(site.http.get(ROOT + name(next_version)))


def test_partial_digest_failure_can_restart_upload(site):
    ok(site.create())
    ok(site.chunk(DATA[:3]))
    refused(site.chunk(b"X" * (len(DATA) - 3), 3))
    site.restart()
    row = site.http.get(ADMIN, headers=account(EDITOR)).json()["versions"][0]
    assert row["uploadedBytes"] == 0 and row["status"] == "draft"
    ok(site.chunk())
