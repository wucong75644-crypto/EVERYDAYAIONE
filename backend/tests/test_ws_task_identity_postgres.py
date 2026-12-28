from uuid import uuid4

import psycopg

from core.local_db import LocalDBClient
from services.websocket_manager import active_task_identity
from tests.test_task_execution_postgres import task_db, composition_db, ecom_db, isolated_db


def test_runtime_authority_is_read_again_after_membership_removal(task_db):
    user, org = str(uuid4()), str(uuid4())
    with psycopg.connect(task_db) as c:
        c.execute("INSERT INTO users(id,credits) VALUES(%s,100)", (user,))
        c.execute("INSERT INTO organizations(id) VALUES(%s)", (org,))
        c.execute("INSERT INTO org_members(org_id,user_id) VALUES(%s,%s)", (org, user))
    db = LocalDBClient(psycopg.conninfo.make_conninfo(task_db, user="everydayai"))
    try:
        assert active_task_identity(db, user, None)
        assert active_task_identity(db, user, org)
        with psycopg.connect(task_db) as c:
            c.execute("DELETE FROM org_members WHERE user_id=%s AND org_id=%s", (user, org))
        assert not active_task_identity(db, user, org)
    finally:
        db.close()
