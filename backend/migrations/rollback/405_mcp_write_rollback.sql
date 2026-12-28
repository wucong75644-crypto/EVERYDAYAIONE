-- Never discard a consumed approval or a native write. A live deployment
-- with such evidence must disable new grants and keep serving reconciliation.
SET LOCAL ROLE everydayai;
LOCK TABLE public.conversation_control_events,public.agent_task_native_writes IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS(SELECT 1 FROM public.conversation_control_events WHERE mcp_consumed_at IS NOT NULL)
    THEN RAISE EXCEPTION 'MCP_APPROVAL_IN_USE'; END IF;
END $$;
-- The restored validated constraint also checks rows outside the current RLS scope.
ALTER TABLE public.agent_task_native_writes DROP CONSTRAINT agent_task_native_writes_domain_check,
    ADD CONSTRAINT agent_task_native_writes_domain_check CHECK(domain IN ('erp','file','video'));
DROP TRIGGER mcp_operation_guard ON public.agent_task_states;
DROP FUNCTION public.guard_mcp_operation();
DROP FUNCTION public.reconcile_agent_mcp_operation(uuid,uuid,uuid,bigint,text,text,text,jsonb,text);
SET LOCAL ROLE everydayai_owner;
DROP FUNCTION public.api_mcp_write_response(text,uuid,text);
DROP FUNCTION public.api_mcp_write_material(uuid,uuid,text,jsonb,text,text);
DROP FUNCTION public.consume_mcp_approval(uuid,uuid,text,text);
DROP FUNCTION public._mcp_approval_identity(public.tasks);
DROP FUNCTION public.api_mcp_write_check(jsonb);
DROP FUNCTION public._mcp_write_access(jsonb,boolean);
SET LOCAL ROLE everydayai;
DROP FUNCTION public._mcp_lock_operation(uuid,uuid,text);
CREATE OR REPLACE FUNCTION public.guard_agent_task_revision_dispatch() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE s public.agent_task_states%ROWTYPE; op jsonb;
BEGIN
 IF TG_TABLE_NAME='agent_task_native_writes' AND NEW.phase='dispatched' AND OLD.phase='prepared' THEN
   SELECT * INTO s FROM public.agent_task_states WHERE owner_task_id=NEW.owner_task_id FOR SHARE;
   SELECT value INTO op FROM jsonb_array_elements(s.state->'operations') WHERE value->>'id'=NEW.operation_id;
   IF s.root_task_id IS NOT NULL AND s.state->>'image_binding_version'='3' AND (jsonb_array_length(public.agent_task_unreviewed_changes(s.root_task_id))>0
     OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(s.state->'steps') step WHERE step->>'id'=op->>'step_id')) THEN
     RAISE EXCEPTION 'TASK_USER_CHANGE_REVIEW_REQUIRED' USING ERRCODE='42501';
   END IF;
 END IF;
 RETURN NEW;
END $$;
REVOKE SELECT,INSERT,UPDATE ON public.agent_task_native_writes FROM everydayai_owner;
DROP TRIGGER mcp_native_guard ON public.agent_task_native_writes;
DROP FUNCTION public.guard_mcp_native_write();
DROP TRIGGER mcp_approval_guard ON public.conversation_control_events;
DROP FUNCTION public.guard_mcp_approval();
DROP INDEX public.mcp_one_dispatch_per_approval;
ALTER TABLE public.conversation_control_events DROP COLUMN mcp_consumed_at;
RESET ROLE;
