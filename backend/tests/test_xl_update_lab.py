"""XL update protocol V1. Synthetic bytes, isolated Ed25519 keys, no external HTTP.

UP-10..15 client-side decisions are exercised by the Node interop suite.
UP-28 below checks content across chunks, not the large-file memory benchmark.
"""

import base64
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.testclient import TestClient

from scripts.xl_update_lab import create_app

PUBLIC = "/xiaolan/releases/"
ADMIN = "/admin/releases"
VERSION = "0.1.1"
NOTES = "小蓝更新\n修复扫码，优化启动。"
DATA = b"abc"
DAY = 86_400_000
NOW = 1_798_506_000_000
ROLES = {
    "submit": "editor",
    "approve": "reviewer",
    "publish": "owner",
    "withdraw": "owner",
}


def filename(version):
    return f"EverydayAi-{version}-win32-x64.exe"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def accepted(response):
    assert 200 <= response.status_code < 300, response.status_code


def rejected(response):
    assert 400 <= response.status_code < 500 or response.status_code == 503


class Lab:
    def __init__(self, root):
        self.root = root
        self.now = NOW
        app = create_app(root, clock=lambda: self.now)
        self.client = TestClient(
            app, base_url="http://127.0.0.1", follow_redirects=False
        )

    def auth(self, role):
        token = (self.root / f"{role}.token").read_text().strip()
        return {"Authorization": f"Bearer {token}"}

    def create(self, version=VERSION, notes=NOTES):
        return self.client.post(
            ADMIN, headers=self.auth("editor"), json=dict(version=version, notes=notes)
        )

    def upload(self, version=VERSION, data=DATA, name=None, checksum=None):
        headers = self.auth("editor") | {
            "X-Filename": name or filename(version),
            "X-Sha256": checksum or digest(data),
        }
        return self.client.put(
            f"{ADMIN}/{version}/upload", headers=headers, content=data
        )

    def step(
        self, action, version=VERSION, *, role=None, sha=digest(DATA), reason="测试撤回"
    ):
        return self.client.post(
            f"{ADMIN}/{version}/{action}",
            headers=self.auth(role or ROLES[action]),
            json={"reason": reason, "sha256": sha},
        )

    def prepare(self, version=VERSION, data=DATA):
        accepted(self.create(version))
        accepted(self.upload(version, data))
        accepted(self.step("submit", version, sha=digest(data)))
        accepted(self.step("approve", version, sha=digest(data)))

    def publish(self, version=VERSION, data=DATA):
        self.prepare(version, data)
        accepted(self.step("publish", version, sha=digest(data)))

    def download(self, version=VERSION):
        return self.client.get(PUBLIC + filename(version))

    def public_key(self):
        pem = (self.root / "public.pem").read_bytes()
        assert (
            pem.startswith(b"-----BEGIN PUBLIC KEY-----") and b"PRIVATE KEY" not in pem
        )
        key = serialization.load_pem_public_key(pem)
        assert isinstance(key, Ed25519PublicKey)
        return key

    def envelope(self):
        response = self.client.get(PUBLIC + "stable.json")
        assert response.status_code == 200 and len(response.content) <= 65536
        assert (
            response.headers["content-type"].lower().replace(" ", "")
            == "application/json;charset=utf-8"
        )
        assert response.headers["cache-control"] == "no-store"
        envelope = response.json()
        assert set(envelope) == {"payload", "signature"}
        raw, signature = [
            base64.b64decode(envelope[k], validate=True)
            for k in ("payload", "signature")
        ]
        assert len(signature) == 64
        self.public_key().verify(signature, raw)
        return raw, signature

    def manifest(self, status="withdrawn"):
        raw, _ = self.envelope()
        entry = json.loads(raw.decode("utf-8"))
        assert entry["product"] == "EverydayAi" and entry["channel"] == "stable"
        assert entry["status"] == status and entry["approved"] is (
            status == "published"
        )
        assert (
            type(entry["expiresAt"]) is int
            and self.now < entry["expiresAt"] <= self.now + 7 * DAY
        )
        if status == "published":
            assert (
                type(entry["publishedAt"]) is int
                and 0 < entry["publishedAt"] <= self.now
            )
        else:
            assert not entry.get("artifacts")
        return entry


@pytest.fixture
def lab(tmp_path):
    service = Lab(tmp_path / "lab")
    with service.client:
        yield service


def test_up01_to_07_visibility_only_after_owner_publish(lab):
    lab.manifest()
    for operation in (
        lab.create,
        lab.upload,
        lambda: lab.step("submit"),
        lambda: lab.step("approve"),
    ):
        accepted(operation())
        lab.manifest()
        rejected(lab.download())
    accepted(lab.step("publish"))
    doc = lab.manifest("published")
    assert doc["version"] == VERSION and doc["notes"] == NOTES
    assert doc["publishedAt"] == NOW
    assert doc["artifacts"] == [
        dict(name=filename(VERSION), sha256=digest(DATA), bytes=len(DATA))
    ]


def test_up08_09_30_independent_environments_and_signature(lab, tmp_path):
    other = Lab(tmp_path / "separate")
    lab.publish()
    with other.client:
        other.manifest()
        rejected(other.download())
        raw, sig = lab.envelope()
        with pytest.raises(InvalidSignature):
            other.public_key().verify(sig, raw)
        with pytest.raises(InvalidSignature):
            lab.public_key().verify(sig, raw + b" ")
    resumed = Lab(lab.root)
    with resumed.client:
        original, signature = resumed.envelope()
        lab.public_key().verify(signature, original)
        assert resumed.manifest("published")["version"] == VERSION


def test_up16_to_18_renewal_keeps_decisions(lab):
    lab.publish()
    original = lab.manifest("published")
    lab.prepare("0.1.2")
    lab.now += 2 * DAY
    renewed = lab.manifest("published")
    assert renewed["expiresAt"] > original["expiresAt"]
    assert renewed == original | {"expiresAt": renewed["expiresAt"]}
    rejected(lab.download("0.1.2"))
    rejected(lab.step("withdraw", reason="  "))
    lab.manifest("published")
    accepted(lab.step("withdraw"))
    withdrawn = lab.manifest()
    lab.now += 2 * DAY
    assert lab.manifest()["expiresAt"] > withdrawn["expiresAt"]
    rejected(lab.download())
    accepted(lab.step("publish", "0.1.2"))
    assert lab.manifest("published")["version"] == "0.1.2"


@pytest.mark.parametrize(
    "replacement",
    [b"xyz", b"abcd", None],
    ids=["UP19-digest", "UP20-size", "UP21-missing"],
)
def test_inconsistent_candidate_keeps_previous_release(lab, replacement):
    lab.publish()
    previous = lab.manifest("published")
    version = "0.1.2"
    lab.prepare(version)
    file = lab.root / "files" / filename(version)
    assert file.read_bytes() == DATA
    if replacement is None:
        file.unlink()
    else:
        file.write_bytes(replacement)
    rejected(lab.step("publish", version))
    assert lab.manifest("published") == previous
    assert lab.download().content == DATA
    rejected(lab.download(version))


def test_up22_26_no_duplicates_or_replacement(lab):
    accepted(lab.create())
    accepted(lab.upload())
    rejected(lab.upload())
    accepted(lab.step("submit"))
    rejected(lab.step("approve", sha=digest(b"other")))
    rejected(lab.step("publish"))
    accepted(lab.step("approve"))
    accepted(lab.step("publish"))
    rejected(lab.create())
    rejected(lab.upload(data=b"replacement"))
    assert lab.download().content == DATA
    assert lab.manifest("published")["artifacts"][0]["sha256"] == digest(DATA)


def test_up23_24_28_direct_download_and_client_recheck(lab):
    # TestClient buffers response data. Only model the client's read / recheck boundary.
    payload = bytes(range(256)) * 8193
    lab.publish(data=payload)
    item = lab.manifest("published")["artifacts"][0]
    with lab.client.stream("GET", PUBLIC + item["name"]) as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-length"] == str(len(payload))
        assert (
            "content-encoding" not in response.headers
            and "location" not in response.headers
        )
        assert (
            response.headers["content-disposition"]
            == f'attachment; filename="{filename(VERSION)}"'
        )
        chunks = response.iter_raw(chunk_size=65536)
        first = next(chunks)
        accepted(lab.step("withdraw", sha=digest(payload)))
        body = first + b"".join(chunks)
    assert (
        body == payload
        and item["bytes"] == len(body)
        and item["sha256"] == digest(body)
    )
    lab.manifest()
    rejected(lab.download())


def test_up25_authority_and_sequence(lab):
    rejected(lab.client.post(ADMIN, json=dict(version=VERSION, notes=NOTES)))
    accepted(lab.create())
    rejected(lab.step("submit"))
    accepted(lab.upload())
    rejected(lab.step("publish"))
    accepted(lab.step("submit"))
    rejected(lab.step("approve", role="editor"))
    accepted(lab.step("approve"))
    for role in ("editor", "reviewer"):
        rejected(lab.step("publish", role=role))
    rejected(lab.client.post(f"{ADMIN}/{VERSION}/publish", json={}))
    lab.manifest()
    accepted(lab.step("publish"))
    rejected(lab.step("withdraw", role="reviewer"))
    lab.manifest("published")


def test_up27_concurrent_renewal_never_resurrects_withdrawal(lab):
    lab.publish()
    lab.now += 2 * DAY
    gate = threading.Barrier(3, timeout=10)

    def renew():
        gate.wait()
        return lab.envelope()

    def withdraw():
        gate.wait()
        accepted(lab.step("withdraw"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(f) for f in (renew, withdraw, renew)]
        for job in jobs:
            job.result(timeout=15)
    lab.manifest()
    lab.now += 2 * DAY
    lab.manifest()
    rejected(lab.download())


@pytest.mark.parametrize(
    "notes", ["", "   ", "文" * 23000], ids=["empty", "blank", "UP29-size"]
)
def test_unpublishable_notes(lab, notes):
    rejected(lab.create(notes=notes))
    lab.manifest()


@pytest.mark.parametrize(
    "invalid",
    [
        "v0.1.1",
        "1.0",
        "1.2.3.4",
        "01.1.1",
        "1.2.3-beta",
        "1.0.0+build",
        "65536.0.0",
        "1.65536.0",
        "1.2.65536",
    ],
)
def test_invalid_versions(lab, invalid):
    rejected(lab.create(invalid))
    lab.manifest()


def test_numeric_order_and_upper_bound(lab):
    lab.publish("1.9.0")
    lab.publish("1.10.0")
    assert lab.manifest("published")["version"] == "1.10.0"
    lab.publish("65535.65535.65535")
    assert lab.manifest("published")["version"] == "65535.65535.65535"


def test_artifact_identity_and_digest(lab):
    accepted(lab.create())
    for name in (
        "EverydayAi-0.1.1-darwin-arm64.pkg",
        "EverydayAi-0.1.1-win32-x64-Setup.exe",
        filename("0.1.2"),
        filename(VERSION).lower(),
    ):
        rejected(lab.upload(name=name))
    rejected(lab.upload(data=b""))
    rejected(lab.upload(checksum=digest(b"other")))
    lab.manifest()
    accepted(lab.upload())


def test_up13_to_15_clock_and_signer_outage(lab, monkeypatch):
    lab.publish()
    original = lab.manifest("published")
    lab.now = NOW - 1
    assert lab.client.get(PUBLIC + "stable.json").status_code == 503
    lab.now = NOW - 8 * DAY
    assert lab.client.get(PUBLIC + "stable.json").status_code == 503

    # Simulate an inaccessible signer, never inspect private key contents.
    key = lab.root / "test.key"
    read = type(key).read_bytes

    def unavailable(path):
        if path == key:
            raise OSError("lab signer offline")
        return read(path)

    lab.now = NOW + 2 * DAY
    with monkeypatch.context() as context:
        context.setattr(type(key), "read_bytes", unavailable)
        assert lab.manifest("published") == original
        lab.now = original["expiresAt"]
        for target in ("stable.json", filename(VERSION)):
            response = lab.client.get(PUBLIC + target)
            assert response.status_code == 503
            assert response.headers["x-request-id"] == response.json()["request_id"]
            assert "lab signer offline" not in response.text
    assert lab.manifest("published")["publishedAt"] == NOW


def test_up29_encoded_size_limit_is_atomic(lab):
    # JSON escape expansion can exceed the wire limit even under 12k characters.
    lab.publish()
    prior = lab.manifest("published")
    version = "0.1.2"
    accepted(lab.create(version, notes="文\u0001" * 6000))
    accepted(lab.upload(version))
    accepted(lab.step("submit", version))
    accepted(lab.step("approve", version))
    assert lab.step("publish", version).status_code == 413
    assert lab.manifest("published") == prior
    rejected(lab.download(version))


def test_notes_lock_history_and_downgrade(lab):
    accepted(lab.create())
    edit = f"{ADMIN}/{VERSION}/edit"
    accepted(
        lab.client.post(edit, headers=lab.auth("editor"), json={"notes": "审核稿"})
    )
    accepted(lab.upload())
    accepted(lab.step("submit"))
    rejected(
        lab.client.post(edit, headers=lab.auth("editor"), json={"notes": "修改稿"})
    )
    accepted(lab.step("approve"))
    accepted(lab.step("publish"))
    assert lab.manifest("published")["notes"] == "审核稿"
    accepted(lab.step("withdraw", reason="暂停推送"))
    lab.prepare("0.1.0")
    rejected(lab.step("publish", "0.1.0"))
    lab.manifest()
    rejected(lab.client.get(ADMIN))
    history = lab.client.get(ADMIN, headers=lab.auth("owner")).json()["audit"]
    assert any(
        row["actor"] == "reviewer"
        and row["action"] == "approve"
        and row["version"] == VERSION
        and row["detail"] == digest(DATA)
        for row in history
    )
    assert any(
        row["actor"] == "owner"
        and row["action"] == "withdraw"
        and row["version"] == VERSION
        and row["detail"] == "暂停推送"
        for row in history
    )


def test_up30_local_only_host(lab):
    for target in (PUBLIC + "stable.json", "/admin"):
        assert (
            lab.client.get(target, headers={"Host": "example.invalid"}).status_code
            == 400
        )


def test_draft_retries_orphan_registration_once(lab):
    accepted(lab.create())
    orphan = lab.root / "files" / filename(VERSION)
    orphan.write_bytes(b"aborted registration")
    rejected(lab.download())
    accepted(lab.upload())
    assert orphan.read_bytes() == DATA
    rejected(lab.upload(data=b"replacement"))
    assert orphan.read_bytes() == DATA
    accepted(lab.step("submit"))
    accepted(lab.step("approve"))
    accepted(lab.step("publish"))
    assert lab.download().content == DATA
