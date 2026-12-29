"""One bounded task snapshot and one fenced summary per admitted project round."""
import asyncio

from psycopg.rows import dict_row

from core.db_scope import DatabaseAccessKind, DatabaseScope, SET_DATABASE_SCOPE_SQL
from core.local_db import _serialize_row
from services.detail_page_recovery import execution_active


def latest_run_tasks(cur, service, project_id, run_id):
    cur.execute("""SELECT DISTINCT ON (o->'plan_source'->>'item_id')
        t.id,t.status,t.created_at,t.error_message,
        jsonb_build_object('fail_code',t.result->>'fail_code') AS result,
        jsonb_build_object('_media_request_v1',jsonb_build_object('origin',
            jsonb_build_object('plan_source',o->'plan_source'))) AS request_params
        FROM public.tasks t CROSS JOIN LATERAL
            (SELECT t.request_params->'_media_request_v1'->'origin' AS o) x
        WHERE t.user_id=%s AND t.org_id IS NOT DISTINCT FROM %s
          AND o->>'project_id'=%s AND o->>'generation_run_id'=%s
        ORDER BY o->'plan_source'->>'item_id',t.created_at DESC,t.id DESC""",
        (service.user_id,service.org_id,project_id,run_id))
    return [_serialize_row(row) for row in cur.fetchall()]


class MaintenanceRound:
    """Sibling jobs keep independent slots. Only active siblings participate."""

    def __init__(self, service, project):
        self.service, self.project = service, project
        self.active = 0
        self.lock = asyncio.Lock()
        self.tasks = None
        self.plans = None

    def _load(self):
        scope = DatabaseScope(self.service.user_id, self.service.org_id, DatabaseAccessKind.RUNTIME)
        with self.service.db.pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            cur.execute(SET_DATABASE_SCOPE_SQL, scope.settings)
            return latest_run_tasks(cur, self.service, self.project['id'], self.project['run_state']['run_id'])

    async def group_tasks(self, plan_id):
        async with self.lock:
            if self.tasks is None:
                self.tasks = await asyncio.to_thread(self._load)
        return [task for task in self.tasks if
                task['request_params']['_media_request_v1']['origin']['plan_source']['plan_id'] == plan_id]

    async def maintain(self, worker, candidate):
        self.active += 1
        try:
            async with self.lock:
                if self.plans is None:
                    self.plans = await asyncio.to_thread(worker._maintenance_plans, self.service, self.project)
            plan = self.plans.get(candidate['id'])
            if not plan or not execution_active(plan):
                return
            if plan['status'] == 'ready':
                tasks = await self.group_tasks(plan['id']) if plan.get('item_ids') else []
            else:
                tasks = []
            await worker._maintain_group(self.service, self.project, plan, tasks)
        finally:
            self.active -= 1
            if not self.active and not worker._maintenance._closed:
                # Fence against resume and receipt publication in a fresh transaction.
                await asyncio.to_thread(worker.aggregate, self.service, self.project, None)
