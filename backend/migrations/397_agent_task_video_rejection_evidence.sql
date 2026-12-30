-- Both initial settlement and a later reservation recheck the same receipt.
-- A child identifier contradicts a claim that no request was accepted.
SET LOCAL ROLE everydayai_owner;
CREATE OR REPLACE FUNCTION public.agent_task_video_rejection_verified(p_result jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT COALESCE(p_result->'tool_result' @> '{"kind":"agent","status":"error",
   "execution":{"status":"succeeded","handler_started":true,"cancelled":false,"cached":false,"replayed":false},
   "audit":{"tool_name":"generate_video"},
   "raw":{"status":"error","metadata":{"accepted":false,"completed":false,"submission_state":"not_accepted"}}}'::jsonb
   AND p_result#>>'{tool_result,raw,metadata,task_id}' IS NULL
   AND p_result#>>'{tool_result,raw,metadata,message_id}' IS NULL,false)
$$;
RESET ROLE;
