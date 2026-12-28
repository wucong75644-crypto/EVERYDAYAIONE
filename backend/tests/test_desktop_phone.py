"""XL-01 通过 ASGI 实测设备授权、手机登录和只读余额。"""

import secrets
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes.desktop_auth import Limited, phone_router
from core.security import hash_password
from services import desktop_sessions
from services.desktop_identity import DesktopIdentity
from services.desktop_sessions import DesktopSessions
from tests import test_sms_delivery
from tests.test_desktop_sessions import ORG, START, USER, VERIFIER
from tests.test_sms_delivery import CODE, PHONE

isolated_redis = test_sms_delivery.isolated_redis
service = test_sms_delivery.service
store = test_sms_delivery.store

PASSWORD = secrets.token_urlsafe(12)


@pytest.fixture(scope="module")
def password_hash():
    return hash_password(PASSWORD)


class Query:
    def __init__(self, rows):
        self.rows = rows

    def select(self, cols):
        self.cols = cols.split(", ")
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    def eq(self, f, v):
        self.rows = [r for r in self.rows if r.get(f) == v]
        return self

    def execute(self):
        return SimpleNamespace(
            data=[{k: r.get(k) for k in self.cols} for r in self.rows]
        )


class ReadOnlyDB:
    """只提供读取操作，使用网站账号写入路径将导致测试失败。"""

    def __init__(self, password_hash):
        self.rows = dict(
            users=[
                dict(
                    id=USER,
                    password_hash=password_hash,
                    phone=PHONE,
                    status="active",
                    nickname="demo",
                    credits=0,
                )
            ],
            organizations=[dict(id=ORG, status="active", name="Example")],
            org_members=[dict(user_id=USER, org_id=ORG, status="active")],
        )

    def table(self, tokens):
        return Query(self.rows[tokens])


@pytest.fixture
def desktop(service, store, password_hash):
    db = ReadOnlyDB(password_hash)
    identity = DesktopIdentity(db, [ORG], model_base_url="https://example.com/api/v1")
    sessions = DesktopSessions(
        store,
        identity.is_member,
        enabled_orgs=[ORG],
        access_seconds=20,
        family_seconds=90,
    )
    limits = set()

    def guard(req, action, subject):
        if action in limits:
            raise Limited(7)

    app = FastAPI()
    app.include_router(
        phone_router(
            sessions=sessions, identity=identity, sms=service, enforce_limit=guard
        )
    )
    client = TestClient(app, raise_server_exceptions=False)

    def auth(path, body, code=200, h=None):
        r = client.post("/api/desktop/auth/" + path, json=body, headers=h or {})
        assert r.status_code == code, (path, r.status_code, r.json().get("error"))
        assert (
            r.headers.get("cache-control") == "no-store" and r.headers["x-request-id"]
        )
        if code == 429:
            assert r.headers.get("Retry-After") == "7"
        if code != 200:
            assert (
                r.json()["request_id"] == r.headers["x-request-id"]
                and PHONE not in r.text
                and PASSWORD not in r.text
            )
        return r.json()

    def login(method="sms"):
        attempt = auth("start", START | {"method": method})
        attempt.pop("expires_in")
        if method == "sms":
            auth("send-code", attempt | dict(phone=PHONE))
            ready = auth("login/phone", attempt | dict(phone=PHONE, code=CODE))
        else:
            ready = auth(
                "login/password", attempt | dict(phone=PHONE, password=PASSWORD)
            )
        assert ready["state"] == START["client_state"]
        return auth(
            "exchange",
            dict(
                client_id=sessions.CLIENT,
                code=ready["code"],
                code_verifier=VERIFIER,
                attempt_id=attempt["attempt_id"],
            ),
        )

    def headers(row):
        return {"Authorization": "Bearer " + row["access_token"], "X-Org-Id": ORG}

    def read(tokens, extra=None):
        return client.get(
            "/api/desktop/bootstrap", headers=headers(tokens) | (extra or {})
        )

    return SimpleNamespace(
        auth=auth, login=login, read=read, db=db, headers=headers, limits=limits
    )


def test_same_account_separate_devices_and_live_balance(desktop):
    sms_session, password_session = desktop.login(), desktop.login("password")
    assert (
        sms_session["user_id"] == password_session["user_id"] == USER
        and sms_session["org_id"] == password_session["org_id"] == ORG
    )
    assert sms_session["session_id"] != password_session["session_id"]
    assert desktop.read(sms_session).json()["credits"]["balance"] == 0
    desktop.db.rows["users"][0]["credits"] = 156
    for tokens in [sms_session, password_session]:
        snapshot = desktop.read(tokens).json()
        assert (
            snapshot["credits"]["balance"] == 156
            and not any(snapshot["capabilities"].values())
            and snapshot["default_model"] is None
        )
    desktop.auth(
        "logout",
        dict(refresh_token=sms_session["refresh_token"]),
        h=desktop.headers(sms_session),
    )
    assert (
        desktop.read(sms_session).status_code == 401
        and desktop.read(password_session).status_code == 200
    )
    nxt = desktop.auth("refresh", dict(refresh_token=password_session["refresh_token"]))
    assert (
        desktop.read(nxt).status_code == 200
        and desktop.read(password_session).status_code == 401
    )


def test_rate_limits_and_cancel_block_delivery(desktop, service):
    start = START | dict(method="sms")
    desktop.limits.add("start")
    desktop.auth("start", start, 429)
    desktop.limits.clear()
    attempt = desktop.auth("start", start)
    attempt.pop("expires_in")
    desktop.limits.update(["send", "verify"])
    desktop.auth("send-code", attempt | dict(phone=PHONE), 429)
    service._client.send_sms_with_options.assert_not_called()
    desktop.auth("login/phone", attempt | dict(phone=PHONE, code=CODE), 429)
    desktop.limits.clear()
    desktop.auth("cancel", attempt)
    desktop.auth("send-code", attempt | dict(phone=PHONE), 400)
    service._client.send_sms_with_options.assert_not_called()


def test_invalid_fields_method_password_and_ambiguous_account(desktop, service):
    attempt = desktop.auth("start", START | dict(method="password"))
    attempt.pop("expires_in")
    desktop.auth(
        "login/password",
        attempt | dict(phone=PHONE, password=PASSWORD, org_id="other"),
        400,
    )
    desktop.auth(
        "login/password", attempt | dict(phone=PHONE, password=PASSWORD + "x"), 400
    )
    desktop.auth("send-code", attempt | dict(phone=PHONE), 400)
    service._client.send_sms_with_options.assert_not_called()
    desktop.db.rows["users"] *= 2
    desktop.auth("login/password", attempt | dict(phone=PHONE, password=PASSWORD), 400)


def test_expired_access_can_refresh(desktop, monkeypatch):
    tokens = desktop.login()
    now = desktop_sessions.time.time()
    monkeypatch.setattr(
        desktop_sessions, "time", SimpleNamespace(time=lambda: now + 21)
    )
    r = desktop.read(tokens)
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_expired"
    t2 = desktop.auth("refresh", dict(refresh_token=tokens["refresh_token"]))
    assert desktop.read(t2).status_code == 200


@pytest.mark.parametrize("mode", ["missing_balance", "changed_org", "member_removed"])
def test_deny_access_without_fabricating_balance(desktop, mode):
    tokens = desktop.login()
    extra = {}
    if mode == "missing_balance":
        desktop.db.rows["users"][0]["credits"] = None
    if mode == "changed_org":
        extra = {"X-Org-Id": "orgB"}
    if mode == "member_removed":
        desktop.db.rows["org_members"].clear()
    r = desktop.read(tokens, extra)
    assert "credits" not in r.json()
    assert r.status_code == (503 if mode == "missing_balance" else 403)


def test_sms_verified_but_not_a_member_is_forbidden(desktop):
    attempt = desktop.auth("start", START | dict(method="sms"))
    attempt.pop("expires_in")
    desktop.auth("send-code", attempt | dict(phone=PHONE))
    members = desktop.db.rows.pop("org_members")
    desktop.db.rows["org_members"] = []
    login = attempt | dict(phone=PHONE, code=CODE)
    result = desktop.auth("login/phone", login, 403)
    assert result["error"]["code"] == "org_forbidden"
    desktop.db.rows["org_members"] = members
    assert desktop.auth("login/phone", login, 400)["error"]["code"] == "invalid_grant"
