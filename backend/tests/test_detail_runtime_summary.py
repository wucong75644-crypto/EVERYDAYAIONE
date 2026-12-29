"""Append-only sources, bounded scanner projections and a reversible legacy backfill."""
from pathlib import Path

import psycopg
import pytest

from services.detail_page_recovery import plan_source
from services.detail_project_tasks import PLAN_PROJECTION
from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_ecommerce_recovery_postgres import ecom_db
from tests.test_detail_page_generation_postgres import page_db, scoped, seed
from tests.test_detail_page_delivery_recovery import delivery_db
from tests.detail_read_fixture import detail_read_schema

MIGRATIONS = Path(__file__).parents[1] / 'migrations'


def test_legacy_backfill_keeps_sources_and_costs(detail_read_schema):
    dsn = detail_read_schema
    user, _, run, plan = seed(dsn)
    with psycopg.connect(dsn) as db:
        db.execute((MIGRATIONS/'rollback/404_detail_runtime_summary_rollback.sql').read_text())
        db.execute("""UPDATE ecom_image_plans SET recovery_state=jsonb_build_object(
            'window_task_id',generation_run_id,'previous_windows',jsonb_build_array(
                jsonb_build_object('attempts','{"old":{"outcome":"uncertain"}}'::jsonb))),
            stage_attempts='[{"status":"completed","usage":{"user_credits":73}}]' WHERE id=%s""", (plan,))
        check = """SELECT stage_attempts,recovery_state,row_version,updated_at
                   FROM ecom_image_plans WHERE id=%s"""
        before = db.execute(check,(plan,)).fetchone()
        db.execute((MIGRATIONS/'404_detail_runtime_summary.sql').read_text())
        assert db.execute("SELECT detail_runtime_summary FROM ecom_image_plans WHERE id=%s",(plan,)).fetchone()[0] is None
    query = f'SELECT {PLAN_PROJECTION} FROM ecom_image_plans WHERE id=%s'
    with scoped(dsn,user) as db:
        summary = db.execute(query,(plan,)).fetchone()[0]
        assert summary['unresolved']
        assert plan_source({'recovery_state':summary,'current_stage':2}) == f'{run}:1:2'
    with psycopg.connect(dsn) as db:
        cached = db.execute("""UPDATE ecom_image_plans SET detail_runtime_summary=NULL
            WHERE id=%s AND source_kind='detail_project' AND detail_runtime_summary IS NULL
            RETURNING detail_runtime_summary""",(plan,)).fetchone()[0]
        assert cached == summary
        assert db.execute(check,(plan,)).fetchone() == before
        refreshed = db.execute("""UPDATE ecom_image_plans SET stage_attempts=stage_attempts || '[{}]'::jsonb,
            recovery_state='{"attempts":{"one":{"usage":{"finish_reason":"SAFETY"}}}}'
            WHERE id=%s RETURNING detail_runtime_summary""",(plan,)).fetchone()[0]
        assert refreshed['attempt_count'] == 2 and refreshed['safety_blocked'] and not refreshed['unresolved']


@pytest.mark.parametrize('size', [100, 10000, 122143, 250000])
def test_live_projection_size_and_history_order_are_bounded(detail_read_schema, size):
    dsn = detail_read_schema
    user, project, run, plan = seed(dsn)
    with psycopg.connect(dsn) as db:
        db.execute("""UPDATE ecom_image_plans SET stage_attempts=(
            SELECT jsonb_agg('{"stage":3,"status":"failed","error":{"code":"ANALYSIS_MEDIA_TIMEOUT"}}'::jsonb)
            FROM generate_series(1,%s)), recovery_state=jsonb_build_object(
                'window_task_id',generation_run_id,'previous_windows',
                (SELECT jsonb_agg('{"attempts":{}}'::jsonb) FROM generate_series(1,7190)))
            WHERE id=%s""",(size,plan))
    with scoped(dsn,user) as db:
        summary = db.execute(f"SELECT {PLAN_PROJECTION} FROM ecom_image_plans WHERE id=%s",(plan,)).fetchone()[0]
        byte_count = len(str(summary).encode())
        assert byte_count < 256
        assert plan_source({'recovery_state':summary,'current_stage':3}) == f'{run}:{size}:3'
        for kind, count in [('stages',size),('windows',7190)]:
            page = db.execute("SELECT read_detail_plan_history(%s,%s,%s,NULL,2)",(project,plan,kind)).fetchone()[0]
            assert page['next_before'] == count-1 and page['total'] == count
            assert [i['ordinal'] for i in page['items']] == [count,count-1]
        print(f'plan_projection stages={size} windows=7190 summary_bytes={byte_count}')
