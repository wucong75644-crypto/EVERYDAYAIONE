"""Failures before planning ownership need exactly one durable business decision."""
import asyncio

import psycopg
from psycopg.types.json import Jsonb
import pytest

from core.local_db import LocalDBClient
from services.detail_page_generation import DetailPageGeneration, DetailPageWorker
from tests.test_chat_image_lifecycle_postgres import isolated_db
from tests.test_ecommerce_recovery_postgres import ecom_db
from tests.test_detail_page_generation_postgres import page_db, seed
from tests.test_detail_page_delivery_recovery import delivery_db
from tests.test_detail_governance_independent import baseline, guarded


@pytest.fixture
def setup_case(guarded, tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr('services.detail_project_service.get_settings',
                        lambda:SimpleNamespace(file_workspace_root=str(tmp_path)))
    user, project, run, plan = seed(guarded)
    raw = LocalDBClient(psycopg.conninfo.make_conninfo(guarded,user='everydayai'),min_size=1,max_size=4)
    try:
        service = DetailPageGeneration(raw,user,None)
        yield service, DetailPageWorker(raw), plan, run
    finally:
        raw.pool.close()


@pytest.mark.parametrize('invalid', ['profile','messages','version','invalid_type','updated','unknown','transient'])
async def test_preclaim_failure_has_one_durable_disposition(setup_case, guarded, invalid, monkeypatch):
    service, worker, plan, run = setup_case
    config = {} if invalid == 'profile' else {'profile':{'wall_seconds':600}}
    snapshot = {'task_type':'main_images','resolved_references':[]}
    if invalid != 'messages':
        snapshot['messages'] = [{'parts':[]}]
    state = {'attempts':{'prior':{'outcome':'uncertain'}}} if invalid=='unknown' else {}
    with psycopg.connect(guarded) as db:
        versions = {'stage_three_delivery_version':[]} if invalid=='invalid_type' else {'prompt_profile':'incorrect'}
        db.execute("""UPDATE ecom_image_plans SET input_snapshot=%s,model_settings=%s,
            recovery_state=%s,prompt_versions=%s WHERE id=%s""",
            (Jsonb(snapshot),Jsonb(config),Jsonb(state),Jsonb(versions),plan))
    candidate = {'id':plan, 'generation_run_id':run}
    if invalid == 'updated':
        candidate = service.db.table('ecom_image_plans').select('*').eq('id',plan).single().execute().data
        with psycopg.connect(guarded) as db:
            db.execute('UPDATE ecom_image_plans SET row_version=row_version+1 WHERE id=%s',(plan,))
    if invalid == 'transient':
        def offline(_):
            raise OSError('temporary')
        monkeypatch.setattr('services.detail_page_generation.plan_resources', offline)
        with pytest.raises(OSError,match='temporary'):
            await worker.run(service,candidate)
    else:
        await asyncio.gather(worker.run(service,candidate), worker.run(service,candidate))
    with psycopg.connect(guarded) as db:
        status, lease, guard, history = db.execute("""SELECT status,lease_token,execution_guard,
            stage_attempts FROM ecom_image_plans WHERE id=%s""",(plan,)).fetchone()
        assert lease is None
        if invalid in ('updated','transient'):
            assert status=='planning' and guard=={} and not history
        elif invalid=='unknown':
            assert not history and guard['reason']=='ECOM_PLAN_EXECUTION_UNCERTAIN'
        else:
            assert status=='failed' and guard['state']=='manual' and guard['claims']==1
            code='PLANNER_RESOURCE_VERSION_MISMATCH' if invalid=='version' else 'DETAIL_PLAN_SNAPSHOT_INVALID'
            assert len(history)==1 and history[0]['error']['code']==guard['reason']==code
    await worker.close()
