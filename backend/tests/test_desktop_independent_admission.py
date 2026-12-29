"""Exercise a late WeCom arrival while device cancellation commits first."""

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from core.local_db import LocalDBClient
from services.desktop_sessions import Forbidden, PersistentDesktopSessions
from services.desktop_wecom import DesktopAdmission
from tests import test_desktop_admission, test_sms_delivery
from tests.test_desktop_sessions import START

cluster = test_desktop_admission.cluster
isolated_redis = test_sms_delivery.isolated_redis


def test_cancel_while_admission_waits_for_organization(cluster, isolated_redis):
    org = str(uuid4())
    db = LocalDBClient(make_conninfo(**cluster, options="-c role=everydayai"))
    sessions = PersistentDesktopSessions(
        isolated_redis,
        lambda *_: True,
        db=db,
        enabled_orgs=[org],
        access_seconds=60,
        family_seconds=600,
    )
    admission = DesktopAdmission(db)
    try:
        with psycopg.connect(**cluster, autocommit=True) as control:
            control.execute(
                "INSERT INTO organizations VALUES (%s,'corp','active',10)", (org,)
            )
            control.execute(
                """INSERT INTO desktop_wecom_admissions
                VALUES (%s,'corp','employee','approval',now(),now(),NULL,NULL)""",
                (org,),
            )
            owner = sessions.start(**(START | dict(org_id=org)))
            aid = owner["attempt_id"]
            sessions.check_pending(aid, "wecom_qr", org)

            def admit(attempt):
                return admission.provision_if_eligible(
                    org_id=org, corp_id="corp", userid="employee", attempt_id=attempt
                )

            with ThreadPoolExecutor(1) as worker:
                with control.transaction():
                    control.execute(
                        "SELECT id FROM organizations WHERE id=%s FOR UPDATE", (org,)
                    )
                    pending = worker.submit(admit, aid)
                    # Confirm the callback reached PG before cancellation; no sleep-based ordering.
                    deadline = time.monotonic() + 2
                    while not control.execute("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                            WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[
                        0
                    ]:
                        assert time.monotonic() < deadline, "admission did not block"
                        time.sleep(0.01)
                    sessions.cancel(aid, owner["attempt_secret"])
                with pytest.raises(Forbidden):
                    pending.result(timeout=5)
            with pytest.raises(Forbidden):
                admit(aid)
            for table in [
                "users",
                "org_members",
                "wecom_user_mappings",
                "credits_history",
            ]:
                assert control.execute(f"SELECT count(*) FROM {table}").fetchone() == (
                    0,
                )
            assert control.execute(
                "SELECT consumed_by FROM desktop_wecom_admissions"
            ).fetchone() == (None,)
            # A new explicit attempt is eligible and consumes the original approval once.
            uid = admit(sessions.start(**(START | dict(org_id=org)))["attempt_id"])
            assert (
                str(
                    control.execute(
                        "SELECT consumed_by FROM desktop_wecom_admissions"
                    ).fetchone()[0]
                )
                == uid
            )
            assert control.execute(
                "SELECT count(*) FROM credits_history"
            ).fetchone() == (1,)
    finally:
        db.close()
