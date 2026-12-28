"""XL-01 桌面授权与设备凭据的单次消费、作用域及并发撤销。"""

import base64
import hashlib
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.desktop_sessions import Denied, DesktopSessions
from tests import test_sms_delivery

isolated_redis = test_sms_delivery.isolated_redis

VERIFIER = secrets.token_urlsafe(45)
ORG, USER = "orgA", "userA"
LOOPBACK = "http://127.0.0.1:51501/oauth/callback"
START = dict(
    client_id=DesktopSessions.CLIENT,
    platform="macos",
    org_id=ORG,
    method="wecom_qr",
    client_state=secrets.token_urlsafe(32),
    code_challenge=base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .decode()
    .rstrip("="),
    code_challenge_method="S256",
)


@pytest.fixture
def sessions(isolated_redis):
    isolated_redis.flushdb()
    return DesktopSessions(
        isolated_redis,
        lambda org_id, user_id: (org_id, user_id) == (ORG, USER),
        enabled_orgs=[ORG],
        access_seconds=5,
        family_seconds=120,
    )


def start(sessions, **kw):
    r = sessions.start(**(START | kw))
    return r["attempt_id"], r["attempt_secret"]


def approve(sessions, attempt_id, method="wecom_qr"):
    sessions.verified(attempt_id, method=method, org_id=ORG, user_id=USER)


def exchange(sessions, attempt_id, code, **kw):
    return sessions.exchange(
        **(
            dict(
                attempt_id=attempt_id,
                code=code,
                client_id=sessions.CLIENT,
                code_verifier=VERIFIER,
            )
            | kw
        )
    )


def new_session(sessions):
    attempt, owner = start(sessions)
    approve(sessions, attempt)
    return exchange(sessions, attempt, sessions.result(attempt, owner)["code"])


def race(fn, n=12):
    barrier = threading.Barrier(n)

    def op(i):
        barrier.wait(timeout=10)
        try:
            return fn(i)
        except Denied:
            return None

    with ThreadPoolExecutor(n) as pool:
        return [r for r in pool.map(op, range(n)) if r is not None]


def test_disabled_by_default_and_recheck_membership_on_exchange(
    sessions, isolated_redis
):
    with pytest.raises(Denied):
        start(
            DesktopSessions(
                isolated_redis, lambda *_: True, access_seconds=5, family_seconds=10
            )
        )
    attempt, owner = start(sessions)
    assert sessions.result(attempt, owner) == {"status": "pending"}
    for method, org_id, user_id in [
        ("sms", ORG, USER),
        ("wecom_qr", "else", USER),
        ("wecom_qr", ORG, "else"),
    ]:
        with pytest.raises(Denied):
            sessions.verified(attempt, method=method, org_id=org_id, user_id=user_id)
    approve(sessions, attempt)
    with pytest.raises(Denied):
        sessions.result(attempt, owner + "x")
    r = sessions.result(attempt, owner)
    assert r["state"] == START["client_state"]
    sessions.check_member = lambda *_: False
    with pytest.raises(Denied):
        exchange(sessions, attempt, r["code"])


def test_parallel_grant_and_exchange(sessions, isolated_redis):
    attempt, owner = start(sessions)
    approve(sessions, attempt)
    outputs = race(lambda _: sessions.result(attempt, owner))
    assert len(outputs) == 1
    code = outputs[0]["code"]
    for kw in [
        dict(code_verifier=VERIFIER[::-1]),
        dict(client_id="other"),
        dict(redirect_uri=LOOPBACK),
    ]:
        with pytest.raises(Denied):
            exchange(sessions, attempt, code, **kw)
    rows = race(lambda _: exchange(sessions, attempt, code))
    assert len(rows) == 1
    t = rows[0]
    assert sessions.access(t["access_token"], ORG) == USER
    assert len(isolated_redis.keys()) == 1
    raw = isolated_redis.get(isolated_redis.keys()[0])
    assert t["access_token"] not in raw and t["refresh_token"] not in raw


def test_only_owner_can_cancel_issued_code(sessions):
    attempt, owner = start(sessions)
    approve(sessions, attempt)
    r = sessions.result(attempt, owner)
    with pytest.raises(Denied):
        sessions.cancel(attempt, owner + "x")
    sessions.cancel(attempt, owner)
    with pytest.raises(Denied):
        exchange(sessions, attempt, r["code"])


@pytest.mark.parametrize(
    "bad",
    [
        "http://localhost:8181/oauth/callback",
        "http://127.0.0.1:99999/oauth/callback",
        LOOPBACK + "?a=1",
        LOOPBACK + "#q",
        LOOPBACK + "/",
    ],
)
def test_reject_invalid_loopback(sessions, bad):
    with pytest.raises(Denied):
        start(sessions, method="wecom_browser", redirect_uri=bad)


def test_browser_grant_bound_to_exact_loopback(sessions):
    attempt, owner = start(sessions, method="wecom_browser", redirect_uri=LOOPBACK)
    approve(sessions, attempt, "wecom_browser")
    with pytest.raises(Denied):
        sessions.result(attempt, owner)
    link, r = sessions.browser_grant(attempt)
    assert link == LOOPBACK
    with pytest.raises(Denied):
        exchange(
            sessions, None, r["code"], redirect_uri=LOOPBACK.replace("51501", "51601")
        )
    assert exchange(sessions, None, r["code"], redirect_uri=LOOPBACK)["user_id"] == USER


def test_grants_and_refresh_never_extend_ttl(sessions, isolated_redis):
    attempt, owner = start(sessions)
    key = isolated_redis.keys()[0]
    assert 0 < isolated_redis.pttl(key) <= 300000
    isolated_redis.pexpire(key, 15000)
    approve(sessions, attempt)
    c = sessions.result(attempt, owner)["code"]
    assert 0 < isolated_redis.pttl(key) <= 15000
    isolated_redis.pexpire(key, 0)
    with pytest.raises(Denied):
        exchange(sessions, attempt, c)
    row = new_session(sessions)
    sid = isolated_redis.keys()[0]
    initial_ttl = isolated_redis.pttl(sid)
    row = sessions.refresh(row["refresh_token"])
    assert 0 < isolated_redis.pttl(sid) <= initial_ttl
    isolated_redis.delete(sid)
    with pytest.raises(Denied):
        sessions.access(row["access_token"], ORG)


def test_family_replay(sessions):
    first = new_session(sessions)
    other = new_session(sessions)
    rotated = sessions.refresh(first["refresh_token"])
    with pytest.raises(Denied):
        sessions.access(first["access_token"], ORG)
    with pytest.raises(Denied):
        sessions.refresh(first["refresh_token"])
    with pytest.raises(Denied):
        sessions.access(rotated["access_token"], ORG)
    assert sessions.access(other["access_token"], ORG) == USER


def test_logout_and_membership(sessions):
    t = new_session(sessions)
    other = new_session(sessions)
    access, r = t["access_token"], t["refresh_token"]
    with pytest.raises(Denied):
        sessions.logout(access, other["refresh_token"], ORG)
    with pytest.raises(Denied):
        sessions.access(access, "other")
    with pytest.raises(Denied):
        sessions.access(r, ORG)
    with pytest.raises(Denied):
        sessions.refresh(access)
    assert sessions.access(access, ORG) == USER
    sessions.check_member = lambda *_: False
    with pytest.raises(Denied):
        sessions.access(access, ORG)
    with pytest.raises(Denied):
        sessions.refresh(r)
    sessions.logout(access, r, ORG)
    sessions.check_member = lambda *_: True
    with pytest.raises(Denied):
        sessions.access(access, ORG)
    with pytest.raises(Denied):
        sessions.refresh(r)
    assert sessions.access(other["access_token"], ORG) == USER


def test_concurrent_logout_refresh(sessions, isolated_redis):
    row = new_session(sessions)
    access, r = row["access_token"], row["refresh_token"]

    def invoke(i):
        if i == 0:
            sessions.logout(access, r, ORG)
            return "loggedout"
        return sessions.refresh(r)

    outputs = race(invoke, 2)
    assert "loggedout" in outputs
    for tokens in outputs:
        if isinstance(tokens, dict):
            with pytest.raises(Denied):
                sessions.access(tokens["access_token"], ORG)
            with pytest.raises(Denied):
                sessions.refresh(tokens["refresh_token"])
    assert not isolated_redis.keys("xl:desktop:session:" + "?" * 43)


def test_rotated_logout_requires_pair(sessions):
    old = new_session(sessions)
    current = sessions.refresh(old["refresh_token"])
    with pytest.raises(Denied):
        sessions.logout(current["access_token"], old["refresh_token"], ORG)
    assert sessions.access(current["access_token"], ORG) == USER
    sessions.logout(old["access_token"], old["refresh_token"], ORG)
    with pytest.raises(Denied):
        sessions.access(current["access_token"], ORG)
    with pytest.raises(Denied):
        sessions.refresh(current["refresh_token"])
