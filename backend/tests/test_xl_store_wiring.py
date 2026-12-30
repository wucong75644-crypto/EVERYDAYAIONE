"""Exercise default XL route wiring with only isolated files and a synthetic owner."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import get_current_user_id, get_db
from api.routes import xl_updates as routes
from services.xl_updates import ReleaseStore
from tests.test_xl_update_production import (
    ADMIN, INDEX, OTHER, OWNER, account, fake_users, resolve_actor,
)
from tests.test_xl_update_timer import INITIAL, timer


@pytest.fixture
def wired_site(tmp_path, monkeypatch):
    # Preserve equality with the deployed path. Replacing CONFIG with tmp_path
    # alone would skip the branch that originally required an absent Unix socket.
    class IsolatedConfig(type(tmp_path)):
        def __truediv__(self, name):
            return tmp_path / name

    config = IsolatedConfig(routes.CONFIG)
    assert config == Path("/etc/xiaolan-update")
    root, out = tmp_path / "store", tmp_path / "out"
    out.mkdir()
    (config / "owner").write_text(OWNER + "\n")
    key = Ed25519PrivateKey.generate()
    public = key.public_key()
    (config / "public.pem").write_bytes(public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    packet = timer.issue(key, INITIAL, time.time_ns() // 1_000_000)
    (out / "0.json").write_bytes(timer.encode(packet))
    registry = ReleaseStore(root, public, outbox=out)
    registry.sync()
    registry.create(OWNER, "1.0.0", "isolated draft")

    monkeypatch.setattr(routes, "CONFIG", config)
    monkeypatch.setattr(routes, "ROOT", root)
    monkeypatch.setattr(routes, "PUBLIC_KEY", config / "public.pem")
    monkeypatch.setattr(routes, "OUTBOX", out)
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(is_production=True))
    if hasattr(routes, "RemoteStore"):
        monkeypatch.setattr("services.xl_local.SOCKET", str(tmp_path / "absent.sock"))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user_id] = resolve_actor
    app.dependency_overrides[get_db] = fake_users
    try:
        with TestClient(app) as client:
            yield client, packet["envelope"]
    finally:
        routes.configured_store.cache_clear()


def test_public_directory_keeps_existing_signed_withdrawal(wired_site):
    client, envelope = wired_site
    response = client.get(INDEX)
    assert response.status_code == 200
    assert response.headers["X-Request-Id"]
    assert response.json() == envelope


def test_bound_owner_reads_existing_registry_without_broker(wired_site):
    client, _ = wired_site
    assert client.get(ADMIN + "/access", headers=account(OWNER)).json() == {"allowed": True}
    assert client.get(ADMIN, headers=account(OTHER)).status_code == 403
    response = client.get(ADMIN, headers=account(OWNER))
    assert response.status_code == 200
    body = response.json()
    assert body["channel"] == "withdrawn"
    assert body["signerReady"] is True
    assert [(v["version"], v["status"]) for v in body["versions"]] == [("1.0.0", "draft")]
