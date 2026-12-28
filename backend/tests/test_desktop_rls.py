"""Exercise real desktop policies under the application role on a socket-only cluster."""
from uuid import uuid4

import psycopg
import pytest

from tests import test_desktop_admission

cluster = test_desktop_admission.cluster


def scope(db, kind, org, user):
    db.execute("""SELECT set_config('app.access_kind', %s, true),
                         set_config('app.org_id', %s, true),
                         set_config('app.actor_user_id', %s, true)""",
               (kind, str(org), str(user)))
    assert db.execute("SELECT current_user").fetchone() == ("everydayai",)


def test_roster_is_read_only_except_one_consumption(cluster):
    org, other, user = uuid4(), uuid4(), uuid4()
    with psycopg.connect(**cluster) as db, db.transaction(force_rollback=True):
        for tenant in (org, other):
            db.execute("INSERT INTO organizations VALUES (%s,'corp','active',10)", (tenant,))
            db.execute("""INSERT INTO desktop_wecom_admissions
                VALUES (%s,'corp','emp','approved',now(),now(),NULL,NULL)""", (tenant,))
        db.execute("SET LOCAL ROLE everydayai")
        scope(db, "authorization", org, user)
        assert db.execute("SELECT org_id FROM desktop_wecom_admissions").fetchall() == [(org,)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute("DELETE FROM desktop_wecom_admissions")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute("""INSERT INTO desktop_wecom_admissions
                VALUES (%s,'corp','other','new',now(),now(),NULL,NULL)""", (org,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute("""UPDATE desktop_wecom_admissions
                SET approval_ref='changed', consumed_by=%s""", (user,))
        assert db.execute("UPDATE desktop_wecom_admissions SET consumed_by=%s",
                          (user,)).rowcount == 1
        with pytest.raises(psycopg.errors.RaiseException), db.transaction():
            db.execute("UPDATE desktop_wecom_admissions SET consumed_by=%s", (uuid4(),))
        for kind in ("runtime", "runtime_admin", "worker"):
            scope(db, kind, org, user)
            assert not db.execute("SELECT * FROM desktop_wecom_admissions").fetchall()
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
                db.execute("DELETE FROM desktop_wecom_admissions")
        db.execute("RESET ROLE")
        assert set(db.execute("""SELECT org_id, consumed_by FROM desktop_wecom_admissions
            WHERE approval_ref='approved' AND removed_at IS NULL""").fetchall()) == {(org, user), (other, None)}


def test_admin_can_read_only_own_org_and_cannot_delete(cluster):
    org, other, user, admin = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(**cluster) as db, db.transaction(force_rollback=True):
        db.execute("SET LOCAL ROLE everydayai")
        db.execute("CREATE TABLE credit_transactions(id uuid PRIMARY KEY)")
        db.execute((test_desktop_admission.SQL / "398_desktop_inference.sql").read_text())
        db.execute("SET LOCAL ROLE everydayai")
        db.execute("INSERT INTO users(id) VALUES (%s)", (user,))
        for tenant in (org, other):
            scope(db, "runtime", tenant, user)
            db.execute("INSERT INTO organizations VALUES (%s,'corp','active',10)", (tenant,))
            tx = uuid4()
            db.execute("INSERT INTO credit_transactions VALUES (%s)", (tx,))
            db.execute("""INSERT INTO desktop_inference
                (id,org_id,user_id,route,key_hash,payload_hash,alias,model_id,price_version,maximum,tx_id,phase)
                VALUES (gen_random_uuid(),%s,%s,'/api/v1/chat/completions',repeat('a',64),
                repeat('b',64),'xl','model','test',1,%s,'reserved')""", (tenant, user, tx))
        scope(db, "runtime_admin", org, admin)
        assert db.execute("SELECT org_id FROM desktop_inference").fetchall() == [(org,)]
        assert db.execute("UPDATE desktop_inference SET maximum=2").rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute("DELETE FROM desktop_inference")
        scope(db, "runtime", org, admin)
        assert not db.execute("SELECT * FROM desktop_inference").fetchall()
        scope(db, "worker", org, user)
        assert db.execute("SELECT count(*) FROM desktop_inference WHERE maximum=1").fetchone() == (2,)
