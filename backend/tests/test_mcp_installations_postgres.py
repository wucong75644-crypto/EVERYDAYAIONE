"""Regression tests for 403 using the scoped facade suite's socket-only database."""

from pathlib import Path
from uuid import uuid4

from psycopg import errors
from psycopg.types.json import Jsonb
import pytest

from tests.test_mcp_scoped_facades_migration import database, set_scope  # noqa: F401
from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401

SQL = Path(__file__).parents[1] / "migrations"
UP = SQL / "403_mcp_installations.sql"
DOWN = SQL / "rollback/403_mcp_installations_rollback.sql"
PROFILE = "a" * 64
DIGEST = "b" * 64
TOOL = {"name": "stable", "remote_name": "remote", "digest": DIGEST}


@pytest.fixture
def managed(database):
    db, org, other_org, owner, admin = database
    db.execute("""
        RESET ROLE;
        GRANT CREATE ON SCHEMA public TO everydayai;
        ALTER TABLE secret_records
            ALTER COLUMN id SET DEFAULT gen_random_uuid(),
            ALTER COLUMN status SET DEFAULT 'active',
            ADD COLUMN user_id uuid, ADD COLUMN created_by uuid, ADD COLUMN updated_by uuid,
            ADD COLUMN updated_at timestamptz, ADD COLUMN expires_at timestamptz;
        SET LOCAL ROLE everydayai
    """)
    db.execute((SQL / "046_tool_audit_log.sql").read_text())
    db.execute("CREATE TABLE audit_fallback PARTITION OF tool_audit_log DEFAULT")
    db.execute((SQL / "267_mcp_tool_audit_columns.sql").read_text())
    db.execute("RESET ROLE")
    db.execute("UPDATE org_members SET role='admin' WHERE user_id=%s", (admin,))
    db.execute("INSERT INTO org_members VALUES (%s,%s,'owner','active')", (other_org, owner))
    db.execute(UP.read_text())
    db.execute("SET SESSION AUTHORIZATION everydayai")
    set_scope(db, owner, org)
    return database


class Installation:
    def __init__(self, db, org):
        self.db, self.org = db, org
        self.instance, self.revision = None, 0
        self.change("install", profile_id="isolated")
        self.change("rotate", fingerprint="c" * 64, envelope={
            "payload_version": 1, "payload_ciphertext": "fixture",
            "wrapped_dek": "fixture", "kek_version": "fixture",
        })

    def change(self, action, **data):
        request = uuid4()
        row = self.db.execute(
            "SELECT api_mcp_change(%s,%s,%s,%s,%s,%s)",
            (self.org, request, self.instance, self.revision, action,
             Jsonb(dict(profile_version=PROFILE, **data))),
        ).fetchone()[0]
        self.instance, self.revision = row["instance_id"], row["revision"]
        return request, self.revision

    def finish(self, ticket, health="connected", **data):
        request, revision = ticket
        row = self.db.execute(
            "SELECT api_mcp_finish(%s,%s,%s,%s,%s)",
            (self.org, request, self.instance, revision, Jsonb(dict(health=health, **data))),
        ).fetchone()[0]
        self.revision = row["revision"]

    def discover(self, *tools):
        self.finish(self.change("discover"), tools=tools, snapshot_digest=DIGEST)

    def read(self):
        return self.db.execute("SELECT api_mcp_installations(%s)", (self.org,)).fetchone()[0]["instances"][0]


@pytest.mark.parametrize("interruption", ["error", "superseded"])
def test_probe_cannot_restore_interrupted_discovery(managed, interruption):
    db, org, *_ = managed
    item = Installation(db, org)
    item.discover(TOOL)
    item.change("approve", snapshot_digest=DIGEST, digests=[DIGEST])
    item.change("enable")
    item.discover(TOOL)
    assert item.read()["approved"] == [DIGEST]
    ticket = item.change("discover")
    if interruption == "error":
        item.finish(ticket, health="error")
    item.finish(item.change("probe"))
    row = item.read()
    assert row["health"] == "connected" and row["tools"] == [TOOL]
    assert row["snapshot_digest"] is None and not row["approved"] and not row["enabled"]
    with pytest.raises(errors.SerializationFailure), db.transaction():
        item.finish(ticket, tools=[TOOL], snapshot_digest=DIGEST)
    with pytest.raises(errors.SerializationFailure), db.transaction():
        item.change("approve", snapshot_digest=DIGEST, digests=[DIGEST])
    with pytest.raises(errors.SerializationFailure), db.transaction():
        item.change("enable")
    item.discover(TOOL)
    assert not item.read()["approved"]


def test_audit_requires_active_scoped_actor_and_current_enabled_mapping(managed):
    db, org, other_org, owner, admin = managed
    item = Installation(db, org)

    def audit(connector=item.instance, capability=DIGEST):
        db.execute("""
            INSERT INTO tool_audit_log(task_id,conversation_id,tool_call_id,user_id,org_id,
                                       connector_id,tool_name,remote_tool_name,capability)
            VALUES ('task','conversation','call',%s,%s,%s,'stable','remote',%s)
        """, (str(owner), str(org), connector, capability))

    item.discover(TOOL)
    item.change("approve", snapshot_digest=DIGEST, digests=[DIGEST])
    with pytest.raises(errors.CheckViolation), db.transaction():
        audit()
    item.change("enable")
    audit()
    for actor, tenant in [(admin, org), (owner, other_org), ("", "")]:
        set_scope(db, actor, tenant)
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            audit()
    audit("test-readonly")
    audit(None)
    set_scope(db, owner, org)
    with pytest.raises(errors.CheckViolation), db.transaction():
        audit(capability="d" * 64)
    db.execute("UPDATE org_members SET role='member' WHERE user_id=%s AND org_id=%s", (owner, org))
    with pytest.raises(errors.InsufficientPrivilege), db.transaction():
        audit()
    assert db.execute("SELECT count(*) FROM tool_audit_log WHERE connector_id=%s",
                      (item.instance,)).fetchone() == (1,)


def test_downgrade_refuses_to_erase_even_uninstalled_instances(managed):
    db, org, *_ = managed
    db.execute("RESET SESSION AUTHORIZATION")
    db.execute(DOWN.read_text())
    db.execute(UP.read_text())
    db.execute("SET SESSION AUTHORIZATION everydayai")
    item = Installation(db, org)
    request, _ = item.change("uninstall")
    db.execute("RESET SESSION AUTHORIZATION")
    with pytest.raises(errors.RaiseException, match="MCP_INSTALLATION_HISTORY_PRESENT"), db.transaction():
        db.execute(DOWN.read_text())
    db.execute("SET SESSION AUTHORIZATION everydayai")
    assert item.read()["removed"]
    receipt = db.execute("SELECT api_mcp_receipt(%s,%s)", (org, request)).fetchone()[0]
    assert receipt["instance_id"] == item.instance and receipt["action"] == "uninstall"
