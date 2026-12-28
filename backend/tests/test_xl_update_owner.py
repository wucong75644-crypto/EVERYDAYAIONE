"""Owner binding, systemd hand-off and explicit action regression."""

import json
import subprocess

import pytest
from api.deps import get_db
from api.routes.xl_updates import bound_owner
from services.xl_signing import LocalSigning
from tests.test_xl_update_production import (
    ADMIN,
    OWNER,
    OTHER,
    REVIEWER,
    MEMBER,
    SHA,
    V,
    account,
    fake_users,
    ok,
    refused,
)
from tests import test_xl_update_timer as cases

channel = cases.channel
INITIAL, timer = cases.INITIAL, cases.timer


@pytest.mark.parametrize("uid", [OTHER, REVIEWER, MEMBER])
def test_other_accounts_have_no_access(channel, uid):
    site, _ = channel
    auth = account(uid)
    assert site.http.get(ADMIN + "/access", headers=auth).json() == {"allowed": False}
    assert site.http.get(ADMIN, headers=auth).status_code == 403
    assert (
        site.http.post(
            ADMIN, headers=auth, json={"version": V, "notes": "test"}
        ).status_code
        == 403
    )
    assert (
        site.http.put(
            ADMIN + "/" + V + "/upload", headers=auth, content=b"abc"
        ).status_code
        == 403
    )
    for action in ["submit", "approve", "publish", "withdraw", "edit"]:
        assert site.step(action, uid, sha256=SHA, reason="test").status_code == 403


def test_no_fallback_and_live_role_check(channel):
    s, _ = channel
    assert s.http.get(ADMIN + "/access", headers=account(OWNER)).json() == {
        "allowed": True
    }
    s.http.app.dependency_overrides[bound_owner] = lambda: ""
    assert s.create().status_code == 403
    s.http.app.dependency_overrides[bound_owner] = lambda: OWNER
    db = fake_users()
    db.table.return_value.select.return_value.eq.side_effect = None
    s.http.app.dependency_overrides[get_db] = lambda: db
    for role, status in [("super_admin", "disabled"), ("user", "active")]:
        db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = {
            "role": role,
            "status": status,
        }
        assert s.create().status_code == 403


def test_signed_one_click_workflow_and_timer_failure(channel, tmp_path):
    site, _ = channel
    config = tmp_path / "cfg"
    config.mkdir()
    (config / "timer.lock").touch()
    active = config / "authorization.json"
    pending = config / "pending.json"
    active.write_text(json.dumps(INITIAL))

    def start():
        timer.tick(
            site.signer,
            json.loads(active.read_bytes()),
            tmp_path / "private",
            site.store.outbox,
            site.now,
            json.loads(pending.read_bytes()) if pending.exists() else None,
        )

    site.store.signing = LocalSigning(config, start)
    site.prepare()
    assert site.read()["status"] == "withdrawn"
    assert site.store.history()["versions"][0]["signable"]
    site.store.signing.start = lambda: (_ for _ in ()).throw(
        subprocess.TimeoutExpired("signer", 1)
    )
    refused(site.step("publish"))
    assert not pending.exists() and site.read()["status"] == "withdrawn"
    site.store.signing.start = start
    ok(site.step("publish"))
    assert site.read()["version"] == V and not pending.exists()
    assert json.loads(active.read_bytes())["generation"] == 1
    refused(site.step("withdraw", reason=""))
    assert site.read()["status"] == "published"
    ok(site.step("withdraw", reason="测试撤回"))
    assert json.loads(active.read_bytes())["generation"] == 2
    assert site.read()["status"] == "withdrawn"
