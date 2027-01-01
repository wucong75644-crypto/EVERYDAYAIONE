-- Replace in place as the 415 owner, retaining existing grants and operation history.
RESET ROLE;
SET LOCAL ROLE everydayai;
SET LOCAL lock_timeout='3s';
DO $guard$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_catalog.pg_proc
    WHERE oid='public.claim_single_file_operation_v1(uuid,uuid,uuid,uuid,text)'::regprocedure
    AND proowner='everydayai'::regrole AND NOT prosecdef)
 THEN RAISE EXCEPTION 'unexpected single-file operation owner or execution mode'; END IF;
END $guard$;

CREATE OR REPLACE FUNCTION public.claim_single_file_operation_v1(
 p_task_id uuid,p_user_id uuid,p_org_id uuid,p_execution_token uuid,p_call_id text)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE t tasks%ROWTYPE; op tool_invocations%ROWTYPE;
BEGIN
 SELECT * INTO t FROM tasks WHERE id=p_task_id AND status='running' AND execution_token=p_execution_token
    AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id FOR UPDATE;
 IF NOT FOUND OR read_single_file_grant_v1(p_task_id,p_user_id,p_org_id)->>'outcome'<>'active'
    THEN RETURN '{"outcome":"unavailable"}'; END IF;
 SELECT * INTO op FROM tool_invocations WHERE task_id=t.id AND turn_id=t.turn_id AND tool_call_id=p_call_id
    AND execution_token=p_execution_token AND status='running' AND tool_name IN ('code_execute','file_analyze') FOR UPDATE;
 IF NOT FOUND OR t.lease_expires_at IS NULL OR t.lease_expires_at<=clock_timestamp()
    OR NOT EXISTS(SELECT FROM single_file_turn_grants WHERE task_id=t.id AND expires_at>clock_timestamp() AND revoked_at IS NULL)
    THEN RETURN '{"outcome":"unavailable"}'; END IF;
 IF op.single_file_started_at IS NOT NULL THEN RETURN '{"outcome":"duplicate"}'; END IF;
 UPDATE tool_invocations SET single_file_started_at=clock_timestamp() WHERE id=op.id;
 RETURN '{"outcome":"claimed"}';
END $$;
RESET ROLE;
