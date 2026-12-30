-- Restore the previous verifier without changing ownership or grants.
SET LOCAL ROLE everydayai_owner;
CREATE OR REPLACE FUNCTION public.agent_task_video_rejection_verified(p_result jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT COALESCE(p_result->'tool_result' @> '{"kind":"agent","status":"error", "execution":{"status":"succeeded","handler_started":true,"cancelled":false,"cached":false,"replayed":false},
 "audit":{"tool_name":"generate_video"},"raw":{"status":"error","metadata":{"accepted":false,"completed":false,"submission_state":"not_accepted"}}}'::jsonb,false)
$$;
RESET ROLE;
