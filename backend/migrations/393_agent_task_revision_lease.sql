SET LOCAL ROLE everydayai;
CREATE OR REPLACE FUNCTION public.check_agent_task_revision_gate(p_task_id uuid,p_execution_token uuid,p_logical_task_id uuid,p_requirements_revision bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE s public.agent_task_states%ROWTYPE; checked jsonb; expires timestamptz;
BEGIN
 SELECT lease_expires_at INTO expires FROM public.tasks WHERE id=p_task_id FOR SHARE;
 checked:=public.read_agent_task_user_change_pending(p_task_id,p_execution_token,p_logical_task_id);
 SELECT * INTO s FROM public.agent_task_states WHERE root_task_id=p_logical_task_id FOR SHARE;
 -- Transaction time can predate every lock wait. Check live time, but
 -- report the interval from statement start for the caller's monotonic clock.
 IF expires IS NULL OR expires<=clock_timestamp() THEN
   RAISE EXCEPTION 'TASK_REVISION_SCOPE_DENIED' USING ERRCODE='42501';
 END IF;
 IF (s.state->>'requirements_revision')::bigint IS DISTINCT FROM p_requirements_revision THEN RETURN jsonb_build_object('outcome','stale'); END IF;
 RETURN jsonb_build_object('outcome',CASE WHEN jsonb_array_length(checked->'events')>0 THEN 'user_change_pending' ELSE 'ready' END,
   'lease_seconds_at_statement',extract(epoch FROM expires-statement_timestamp()));
END $$;
RESET ROLE;
