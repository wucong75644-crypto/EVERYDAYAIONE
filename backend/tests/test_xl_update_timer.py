"""An isolated timer, independent receipt verifier and simulated website administrators."""

import importlib.util
from pathlib import Path

import pytest

from tests.test_xl_update_production import (
    DAY,
    DATA,
    NOW,
    NOTES,
    SHA,
    V,
    Site,
    ok,
    refused,
)

spec = importlib.util.spec_from_file_location(
    "timer", Path(__file__).resolve().parents[2] / "deploy/xiaolan/signer.py"
)
timer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(timer)
INITIAL = dict(generation=0, action="initialize")
PUBLISH = dict(
    generation=1,
    action="publish",
    version=V,
    sha256=SHA,
    bytes=len(DATA),
    notes=NOTES,
    publishedAt=NOW,
)
WITHDRAW = dict(generation=2, action="withdraw", version=V, sha256=SHA)


@pytest.fixture
def channel(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    site = Site(tmp_path / "site")
    site.store.outbox.mkdir()

    def tick(active, pending=None):
        timer.tick(site.signer, active, private, site.store.outbox, site.now, pending)
        site.store.sync()

    tick(INITIAL)
    with site.http:
        yield site, tick


def test_confirm_then_activate_and_renew(channel):
    s, tick = channel
    assert s.read()["status"] == "withdrawn"
    s.prepare()
    tick(INITIAL, PUBLISH)
    assert s.store.history()["versions"][0]["signable"]
    assert s.read()["status"] == "withdrawn"
    ok(s.step("publish"))
    assert s.read()["version"] == V
    tick(PUBLISH)
    s.now += DAY
    tick(PUBLISH, WITHDRAW)
    assert s.read()["publishedAt"] == NOW and s.read()["expiresAt"] == s.now + 3 * DAY
    ok(s.step("withdraw", reason="撤回演练"))
    tick(WITHDRAW)
    s.now += DAY
    tick(WITHDRAW)
    assert s.read()["status"] == "withdrawn"
    assert s.read()["expiresAt"] == s.now + 3 * DAY
    with pytest.raises(ValueError):
        tick(PUBLISH)


def test_stale_or_abandoned_plan_never_replaces_current(channel):
    s, tick = channel
    s.prepare()
    tick(INITIAL, PUBLISH)
    s.now += 4 * DAY
    tick(INITIAL, PUBLISH)
    assert s.read()["expiresAt"] == s.now + 3 * DAY
    refused(s.step("publish"))
    tick(INITIAL)
    assert not (s.store.outbox / "1.json").exists()
    with pytest.raises(ValueError):
        tick(PUBLISH)
    tick(INITIAL, PUBLISH | {"publishedAt": s.now})
    ok(s.step("publish"))


def test_no_outbox_corruption_or_replay(channel, caplog):
    s, tick = channel
    (s.store.outbox / "0.json").write_bytes(b"{}")
    s.now += 61 * 3600000
    s.store.sync()
    assert "12 hours" in caplog.text
    assert s.read()["status"] == "withdrawn"
    tick(INITIAL)
    assert s.read()["expiresAt"] == s.now + 3 * DAY


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": 3},
        {"action": "sign"},
        {"raw": "data"},
        {"sha256": "bad"},
        {"version": "01.0.0"},
        {"bytes": True},
        {"publishedAt": NOW + 1},
        {"notes": ""},
    ],
)
def test_reject_invalid_scope(channel, changes):
    s, tick = channel
    with pytest.raises(ValueError):
        tick(INITIAL, PUBLISH | changes)
    assert s.read()["status"] == "withdrawn"


def test_bad_pending_never_interrupts_active_renewal(channel, tmp_path):
    site, tick = channel
    tick(INITIAL, PUBLISH)
    malformed = tmp_path / "pending.json"
    malformed.write_text("{")
    site.now += DAY
    with pytest.raises(ValueError, match="active maintained"):
        tick(INITIAL, malformed)
    site.store.sync()
    assert site.read()["expiresAt"] == site.now + 3 * DAY
    assert not (site.store.outbox / "1.json").exists()
