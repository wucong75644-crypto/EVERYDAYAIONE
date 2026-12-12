"""Durable personal-account tasks and cross-worker leases; never creates provider jobs."""
import json
from uuid import UUID, uuid4


class TaskStore:
    def __init__(self, pool=None):
        self._pool = pool

    async def pool(self):
        if self._pool is None:
            from core.database import get_async_db
            self._pool = (await get_async_db()).pool
        return self._pool

    async def query(self, sql, params=(), many=False):
        async with (await self.pool()).connection() as conn:
            cursor = await conn.execute(sql, params)
            return await cursor.fetchall() if many else await cursor.fetchone()

    async def reserve(self, request_key, fingerprint, payload, callback_base=None, retry_policy=None):
        local_id = uuid4()
        payload = dict(payload)
        if callback_base:
            payload["callBackUrl"] = callback_base.rstrip("/")+"/api/kie-mcp-callback/"+str(local_id)
        row = await self.query('''INSERT INTO public.kie_mcp_video_tasks
            (id,active_callback_id,request_key,fingerprint,payload,retry_policy) VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb)
            ON CONFLICT(request_key) DO NOTHING RETURNING *''',
            (local_id, local_id, request_key, fingerprint, json.dumps(payload), json.dumps(retry_policy or {})))
        if row:
            return row, True
        row = await self.query('SELECT * FROM public.kie_mcp_video_tasks WHERE request_key=%s', (request_key,))
        if row['fingerprint'] != fingerprint:
            raise ValueError('request_key already belongs to a different request')
        return row, False

    async def get(self, reference):
        return await self.query('''SELECT * FROM public.kie_mcp_video_tasks
            WHERE id::text=%s OR provider_task_id=%s
            OR attempt_history @> %s::jsonb ORDER BY (id::text=%s) DESC LIMIT 1''',
            (reference, reference, json.dumps([{'provider_task_id': reference}]), reference))

    async def by_key(self, request_key):
        return await self.query('SELECT * FROM public.kie_mcp_video_tasks WHERE request_key=%s', (request_key,))

    async def bind(self, local_id, provider_id, callback_id=None):
        row = await self.query('''UPDATE public.kie_mcp_video_tasks SET provider_task_id=%s,
            state=CASE WHEN state='submission_unknown' THEN 'waiting' ELSE state END,
            updated_at=now(),next_check_at=CASE WHEN state='retry_wait' THEN next_check_at ELSE now() END
            WHERE id=%s AND active_callback_id=%s
            AND (provider_task_id IS NULL OR provider_task_id=%s) RETURNING *''',
            (provider_id, local_id, callback_id or local_id, provider_id))
        if not row:
            raise ValueError('Provider task identity conflict; do not resubmit')
        await self.notify(row)
        return row

    async def wake(self, local_id, candidate):
        return await self.query('''UPDATE public.kie_mcp_video_tasks SET callback_candidate=%s,
            next_check_at=now() WHERE active_callback_id=%s AND state NOT IN ('success','fail','retry_wait')
            AND (provider_task_id IS NULL OR provider_task_id=%s) RETURNING id''',
            (candidate, local_id, candidate))

    async def claim(self):
        return await self.query('''WITH next AS (
            SELECT id FROM public.kie_mcp_video_tasks WHERE next_check_at<=now()
            AND (lease_until IS NULL OR lease_until<now()) AND (
                (state NOT IN ('success','fail') AND (provider_task_id IS NOT NULL OR callback_candidate IS NOT NULL))
                OR (state='success' AND storage_state<>'stored'))
            ORDER BY next_check_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE public.kie_mcp_video_tasks t SET lease_token=%s,lease_until=now()+interval '180 seconds'
            FROM next WHERE t.id=next.id RETURNING t.*''', (uuid4(),))

    async def notify(self, row):
        from services.kie_mcp_events import publish
        await publish(row)

    async def finish(self, row, delay_seconds=10, release_lease=True, **changes):
        allowed = {'provider_task_id','callback_candidate','state','source_urls','archived_urls',
                   'storage_state','credits_consumed','error_code','failure','retry_stop_reason','archive_recovery'}
        if not changes.keys() <= allowed:
            raise ValueError('Invalid task update')
        fields, values = [], []
        for key, value in changes.items():
            fields.append(key+'=%s'+('::jsonb' if key.endswith('_urls') or key in ('failure', 'archive_recovery') else ''))
            values.append(json.dumps(value) if key.endswith('_urls') or key in ('failure', 'archive_recovery') else value)
        if release_lease:
            fields += ["lease_token=NULL", "lease_until=NULL"]
        fields += ["updated_at=now()",
                   "next_check_at=CASE WHEN callback_candidate IS DISTINCT FROM %s AND state NOT IN ('success','fail','retry_wait') "
                   "THEN now() ELSE now()+(%s * interval '1 second') END"]
        saved = await self.query('UPDATE public.kie_mcp_video_tasks SET '+','.join(fields)+
            ' WHERE id=%s AND lease_token=%s AND (provider_task_id IS NULL OR %s::text IS NULL OR provider_task_id=%s) RETURNING *',
            (*values, row.get('callback_candidate'), delay_seconds, row['id'], row['lease_token'], changes.get('provider_task_id'), changes.get('provider_task_id')))
        await self.notify(saved)
        return saved

    async def begin_retry(self, row, repaired_payload=None):
        """One lease holder may cross the POST boundary once; crashes remain unknown, never requeued."""
        from services.kie_mcp_recovery import retry_stop_reason
        if row['state'] != 'retry_wait' or retry_stop_reason(row, row['failure']):
            return None
        callback_id = uuid4()
        payload = dict(repaired_payload or row['payload'])
        payload['callBackUrl'] = payload['callBackUrl'].rsplit('/', 1)[0]+'/'+str(callback_id)
        snapshot = {'attempt_number': row['attempt_number'], 'provider_task_id': row['provider_task_id'],
                    'payload': row['payload'], 'media_repaired': repaired_payload is not None, 'state': 'fail', 'credits_consumed': str(row['credits_consumed']), 'failure': row['failure']}
        saved = await self.query('''UPDATE public.kie_mcp_video_tasks SET
            attempt_history=attempt_history || %s::jsonb, attempt_number=attempt_number+1,
            active_callback_id=%s,payload=%s::jsonb,failure=%s::jsonb,provider_task_id=NULL,callback_candidate=NULL,
            state='submission_unknown',credits_consumed=NULL,error_code=NULL,retry_stop_reason=NULL,
            lease_token=NULL,lease_until=NULL,updated_at=now()
            WHERE id=%s AND lease_token=%s AND lease_until>now() AND state='retry_wait'
            AND attempt_number=%s AND attempt_number<3 AND credits_consumed=0
            AND failure->>'retryable'='true' RETURNING *''',
            (json.dumps([snapshot]), callback_id, json.dumps(payload), json.dumps(row['failure']), row['id'], row['lease_token'], row['attempt_number']))
        await self.notify(saved)
        return saved

    async def listing(self, before=None, limit=20):
        if before is not None:
            UUID(before)
            return await self.query('''SELECT * FROM public.kie_mcp_video_tasks WHERE
                (created_at,id)<(SELECT created_at,id FROM public.kie_mcp_video_tasks WHERE id=%s)
                ORDER BY created_at DESC,id DESC LIMIT %s''', (before, limit), many=True)
        return await self.query('SELECT * FROM public.kie_mcp_video_tasks ORDER BY created_at DESC,id DESC LIMIT %s',
                                (limit,), many=True)
