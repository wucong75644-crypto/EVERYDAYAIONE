"""404 reads only a current, approved installation via the socket-only 403 fixture."""
from uuid import uuid4

from psycopg import errors
import pytest

from tests.test_mcp_installations_postgres import (
    DIGEST, PROFILE, SQL, TOOL, Installation, managed,  # noqa: F401
)
from tests.test_mcp_scoped_facades_migration import database, set_scope  # noqa: F401
from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401

UP = SQL / "404_mcp_read_material.sql"
DOWN = SQL / "rollback/404_mcp_read_material_rollback.sql"
READ = "SELECT public.api_mcp_read_material(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
OTHER = {"name": "second", "remote_name": "other", "digest": "d" * 64}


def migrate(db, path):
    db.execute("RESET SESSION AUTHORIZATION")
    db.execute(path.read_text())
    db.execute("SET SESSION AUTHORIZATION everydayai")


@pytest.fixture
def enabled(managed):
    db, org, *_ = managed
    item = Installation(db, org)
    item.discover(TOOL, OTHER)
    item.change("approve", snapshot_digest=DIGEST, digests=[DIGEST])
    item.change("enable")
    migrate(db, UP)
    return item


def arguments(item, include=True):
    return [item.org, item.instance, item.revision, PROFILE, 1, DIGEST, DIGEST,
            TOOL["name"], TOOL["remote_name"], include]


def denied(db, args):
    with pytest.raises(errors.InsufficientPrivilege), db.transaction():
        db.execute(READ, args)


def test_read_material_binds_each_input_and_can_omit_secrets(enabled):
    db = enabled.db
    assert db.execute(READ, arguments(enabled, False)).fetchone()[0] == {"credential_version": 1}
    args = arguments(enabled)
    assert db.execute(READ, args).fetchone()[0] == {
        "credential_version": 1,
        "envelope": {"payload_ciphertext": "fixture", "wrapped_dek": "fixture",
                     "kek_version": "fixture", "payload_version": 1},
    }
    changes = [uuid4(), uuid4(), enabled.revision - 1, "e" * 64, 2, "f" * 64,
               OTHER["digest"], OTHER["name"], OTHER["remote_name"]]
    for index in range(len(args)):
        denied(db, args[:index] + [None] + args[index + 1:])
    for index, value in enumerate(changes):
        denied(db, args[:index] + [value] + args[index + 1:])
    # A complete, valid sibling definition still lacks its own approval.
    denied(db, args[:6] + [OTHER["digest"], OTHER["name"], OTHER["remote_name"], True])


def test_read_material_rechecks_organization_actor_and_membership(managed, enabled):
    db, org, other_org, owner, admin = managed
    for user, tenant in ((admin, org), (owner, other_org), ("", "")):
        set_scope(db, user, tenant)
        denied(db, arguments(enabled))
    set_scope(db, owner, org)
    db.execute("UPDATE org_members SET role='member' WHERE org_id=%s AND user_id=%s", (org, owner))
    denied(db, arguments(enabled))


def test_expiry_and_disable_block_even_directory_preflight(enabled):
    db = enabled.db
    db.execute("RESET SESSION AUTHORIZATION")
    db.execute("UPDATE secret_records SET expires_at=clock_timestamp()-interval '1 second'")
    db.execute("SET SESSION AUTHORIZATION everydayai")
    for include in (True, False):
        denied(db, arguments(enabled, include))
    db.execute("RESET SESSION AUTHORIZATION")
    db.execute("UPDATE secret_records SET expires_at=clock_timestamp()+interval '1 hour'")
    db.execute("SET SESSION AUTHORIZATION everydayai")
    assert db.execute(READ, arguments(enabled)).fetchone()[0]["credential_version"] == 1
    pending = enabled.change("probe")
    denied(db, arguments(enabled))
    enabled.finish(pending)
    assert db.execute(READ, arguments(enabled, False)).fetchone()[0] == {"credential_version": 1}
    previous = arguments(enabled)
    enabled.change("disable")
    denied(db, previous)
    for include in (True, False):
        denied(db, arguments(enabled, include))


def test_only_application_can_call_and_rollback_preserves_403(enabled):
    db = enabled.db
    before = enabled.read()
    for role in ("everydayai_runtime", "everydayai_worker", "everydayai_sync", "everydayai_wecom_runtime"):
        db.execute("RESET SESSION AUTHORIZATION")
        assert db.execute(
            "SELECT has_function_privilege(%s, oid, 'EXECUTE') FROM pg_proc "
            "WHERE proname='api_mcp_read_material'", (role,),
        ).fetchall() == [(False,)]
        db.execute(f"SET SESSION AUTHORIZATION {role}")
        denied(db, arguments(enabled))
    migrate(db, DOWN)
    with pytest.raises(errors.UndefinedFunction), db.transaction():
        db.execute(READ, arguments(enabled))
    assert enabled.read() == before
    migrate(db, UP)
    assert db.execute(READ, arguments(enabled)).fetchone()[0]["credential_version"] == 1
