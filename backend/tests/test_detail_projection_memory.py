"""Opt-in comparison of real PostgreSQL results on synthetic history (no provider)."""
import gc
import os
import time
import tracemalloc

import psycopg
import pytest

from services.detail_project_tasks import PLAN_PROJECTION
from tests.test_detail_governance_independent import baseline, guarded
from tests.test_detail_page_generation_postgres import seed, page_db, scoped
from tests.test_detail_page_delivery_recovery import delivery_db
from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_ecommerce_recovery_postgres import ecom_db


def measure(db, columns, project):
    gc.collect()
    tracemalloc.start()
    try:
        started = time.monotonic()
        rows = db.execute(f'SELECT {columns} FROM ecom_image_plans WHERE project_id=%s',
                          (project,)).fetchall()
        assert len(rows) == 2
        return tracemalloc.get_traced_memory()[1], time.monotonic() - started
    finally:
        tracemalloc.stop()


@pytest.mark.skipif(os.getenv('DETAIL_MEMORY_BENCH') != '1', reason='opt-in large PostgreSQL fixture')
def test_projected_plan_peak(guarded):
    user, project, _, plan = seed(guarded, combined=True)
    peaks = []
    for total in (100, 10000, 122143, 250000):
        with psycopg.connect(guarded) as db:
            db.execute("""UPDATE ecom_image_plans SET
                stage_attempts=(SELECT jsonb_agg(jsonb_build_object(
                  'stage',3,'status','failed','error',jsonb_build_object(
                   'code','ANALYSIS_MEDIA_TIMEOUT','category','business','message','图片准备超时')))
                  FROM generate_series(1,CASE WHEN id=%s THEN %s ELSE %s END)),
                recovery_state=jsonb_build_object('previous_windows',
                  (SELECT jsonb_agg(jsonb_build_object('counts','{}'::jsonb,'attempts','{}'::jsonb,
                    'version',1,'window',i)) FROM generate_series(1,CASE WHEN id=%s THEN 4053 ELSE 3137 END) i))
                WHERE project_id=%s""",
                (plan, 87831 if total == 122143 else total // 2,
                 34312 if total == 122143 else total // 2, plan, project))
        with scoped(guarded, user) as db:
            old, elapsed = measure(db, '*', project)
            new, duration = measure(db, 'id,status,execution_guard,' + PLAN_PROJECTION, project)
            print(f'n={total} peak_bytes={old}/{new} seconds={elapsed:.4f}/{duration:.4f}')
            assert new < old * .2
            peaks.append(new)
    assert max(peaks) < min(peaks) + 65536


def test_control_and_history_use_real_scoped_queries(guarded, tmp_path, monkeypatch):
    from uuid import uuid4
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes.detail_project import get_detail_project_service, router
    from services.detail_project_service import DetailProjectService
    from core.local_db import LocalDBClient
    from core.org_scoped_db import OrgScopedDB
    from types import SimpleNamespace

    user, project, run, plan = seed(guarded)
    monkeypatch.setattr('services.detail_project_service.get_settings',
                        lambda: SimpleNamespace(file_workspace_root=str(tmp_path)))
    raw = LocalDBClient(psycopg.conninfo.make_conninfo(guarded, user='everydayai'), min_size=1, max_size=2)
    try:
        service = DetailProjectService(OrgScopedDB(raw, None), user, None)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_detail_project_service] = lambda: service
        url = f'/detail-projects/{project}/plans/{plan}'
        body = dict(run_id=run, expected_epoch=0, request_id=str(uuid4()), action='pause')
        with TestClient(app) as client:
            assert client.post(url+'/control', json={**body, 'extra': True}).status_code == 422
            for _ in range(2):
                res = client.post(url+'/control', json=body)
                assert res.json()['data']['execution_guard'] == {
                    'state':'paused', 'epoch':1, 'reason':'DETAIL_PAUSED'}
            assert client.get(url+'/history?kind=windows&limit=51').status_code == 422
            result = client.get(url+'/history?kind=stages&limit=1').json()
            assert result['data'] == {'items': [], 'total': 0, 'next_before': None}
        with scoped(guarded, user) as db:
            assert db.execute("SELECT count(*) FROM detail_execution_controls WHERE plan_id=%s",
                              (plan,)).fetchone()[0] == 1
    finally:
        raw.pool.close()
