"""Opt-in, socket-only mixed-load probe. Run with DETAIL_LOAD_PROFILE=1 and pytest -s.

Two independent readers exercise either the old full-row discovery or the new
maintenance projection. A separate client requests an unrelated normal project
through the same status service under both loads. Reports are measurements, not
a production sizing model or an HTTP / 24-hour stability certification.
"""
import math
import multiprocessing
import os
import time
from types import SimpleNamespace

import psutil
import psycopg
import pytest

from core.local_db import LocalDBClient
from services.detail_page_generation import DetailPageWorker, page_scope
from services.detail_project_tasks import DetailProjectTasks
from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_detail_governance_independent import baseline, guarded
from tests.test_detail_page_delivery_recovery import delivery_db
from tests.test_detail_page_generation_postgres import page_db, seed
from tests.test_ecommerce_recovery_postgres import ecom_db


DURATION = 4
PERIOD = .25


def _client(dsn, case, mode, gate, reports):
    user, project, run, _ = case
    client = LocalDBClient(psycopg.conninfo.make_conninfo(dsn, user='everydayai'),
                           min_size=1, max_size=1)
    try:
        service = SimpleNamespace(db=page_scope(client, user, None))
        tasks = DetailProjectTasks(SimpleNamespace(db=client, user_id=user, org_id=None))
        current = {'id': project, 'run_state': {'run_id': run}}
        assert tasks.status([project])[0]['display_status'] == 'queued'
        process = psutil.Process()
        initial = peak = process.memory_info().rss
        durations = []
        gate.wait(timeout=30)
        start = time.monotonic()
        while time.monotonic() - start < DURATION:
            tick = time.monotonic()
            if mode == 'front':
                row = tasks.status([project])[0]
                assert str(row['id']) == project and row['expected_count'] == 7
            elif mode == 'legacy':
                plans = service.db.table('ecom_image_plans').select('*').eq('project_id', project).execute().data
                assert sum(len(p['stage_attempts']) for p in plans) == 122143
            else:
                plans = DetailPageWorker._maintenance_plans(service, current)
                assert sum(p['recovery_state']['attempt_count'] for p in plans.values()) == 122143
                assert all('stage_attempts' not in p for p in plans.values())
            durations.append(1000 * (time.monotonic() - tick))
            peak = max(peak, process.memory_info().rss)
            if mode != 'front':
                del plans
                # Do not let the faster query create an artificial retry storm.
                time.sleep(max(0, tick + PERIOD - time.monotonic()))
        elapsed = time.monotonic() - start
        reports.put((mode, len(durations), len(durations)/elapsed,
                     sorted(durations)[math.ceil(.95 * len(durations)) - 1],
                     (peak - initial) / (1024**2)))
    finally:
        client.pool.close()


def _round(dsn, normal, history, mode):
    ctx = multiprocessing.get_context('spawn')
    gate = ctx.Barrier(3)
    reports = ctx.Queue()
    clients = [ctx.Process(target=_client, args=(dsn, case, role, gate, reports))
               for case, role in ((normal, 'front'), (history, mode), (history, mode))]
    try:
        for client in clients:
            client.start()
        for client in clients:
            client.join(50)
            assert client.exitcode == 0
        result = sorted(reports.get(timeout=3) for _ in clients)
        print(f'{mode} (role, reads, reads/s, p95 ms, peak sampled RSS increase MiB) {result}')
        assert all(r[1] > 1 for r in result)
        return max(r[-1] for r in result if r[0] == mode)
    finally:
        for client in clients:
            if client.is_alive():
                client.kill()
                client.join()
        reports.close()


@pytest.mark.skipif(os.getenv('DETAIL_LOAD_PROFILE') != '1', reason='opt-in multiprocess load')
def test_mixed_reads(guarded):
    assert psycopg.conninfo.conninfo_to_dict(guarded)['host'].startswith('/')
    normal = seed(guarded)
    history = seed(guarded, combined=True)
    _, project, _, plan = history
    with psycopg.connect(guarded) as db:
        db.execute("""UPDATE ecom_image_plans SET
            stage_attempts=(SELECT jsonb_agg('{"stage":3,"status":"failed","error":{
              "code":"ANALYSIS_MEDIA_TIMEOUT","message":"图片准备超时"}}'::jsonb)
              FROM generate_series(1,CASE WHEN id=%s THEN 87831 ELSE 34312 END)),
            recovery_state=jsonb_build_object('previous_windows',
              (SELECT jsonb_agg(jsonb_build_object('attempts','{}'::jsonb,'window',i))
               FROM generate_series(1,CASE WHEN id=%s THEN 4053 ELSE 3137 END) i))
            WHERE project_id=%s""", (plan, plan, project))
    previous, current, repeated, control = [
        _round(guarded, normal, history, mode)
        for mode in ('legacy', 'projected', 'projected', 'legacy')
    ]
    assert max(current, repeated) < min(previous, control) * .2
