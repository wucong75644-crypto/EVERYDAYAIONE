DO $$ DECLARE v_owner text; BEGIN
    SELECT pg_get_userbyid(relowner) INTO v_owner FROM pg_class
     WHERE oid='public.conversation_turn_checkpoints'::regclass;
    IF v_owner NOT IN ('everydayai','everydayai_owner') THEN
        RAISE EXCEPTION 'TASK_EXECUTION_CHECKPOINT_OWNER_UNSUPPORTED';
    END IF;
    EXECUTE format('SET LOCAL ROLE %I',v_owner);
END $$;
DROP TRIGGER task_image_evidence_guard ON public.conversation_turn_checkpoints;
SET LOCAL ROLE everydayai;
DROP TRIGGER task_evidence_guard ON public.agent_task_states;
DROP FUNCTION public.guard_agent_call_evidence();
-- Stop new mixed submissions first. No stored record is rewritten.
SET LOCAL ROLE everydayai;
DO $migration$
DECLARE definition text := pg_get_functiondef('public.agent_task_direct_records_valid(jsonb)'::regprocedure);
BEGIN
 IF strpos(definition,'public.agent_task_call_shape(')=0 THEN RAISE EXCEPTION 'unexpected direct record contract'; END IF;
 EXECUTE replace(definition,'public.agent_task_call_shape(','public.agent_task_content_record_projection(');
END $migration$;
CREATE OR REPLACE FUNCTION public.agent_task_direct_extension_valid(p_old jsonb,p_new jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT COALESCE(public.agent_task_direct_extension_valid_before377(
        public.agent_task_content_record_projection(p_old),public.agent_task_content_record_projection(p_new)),false)
$$;
DROP FUNCTION public.agent_task_call_shape(jsonb);
RESET ROLE;
