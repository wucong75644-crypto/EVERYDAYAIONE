-- Empty-installation rollback only. With data, disable management and roll back
-- the application while retaining all instances, revocations and audit history.
SET LOCAL ROLE everydayai_owner;
LOCK TABLE public.mcp_installations, public.mcp_installation_requests IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM public.mcp_installations)
       OR EXISTS (SELECT FROM public.mcp_installation_requests)
    THEN RAISE EXCEPTION 'MCP_INSTALLATION_HISTORY_PRESENT'; END IF;
END $$;
SET LOCAL ROLE everydayai;
DROP TRIGGER mcp_validate_tool_source ON public.tool_audit_log;
ALTER TABLE public.tool_audit_log DROP CONSTRAINT tool_audit_mcp_connector_allowlist,
    ADD CONSTRAINT tool_audit_mcp_connector_allowlist CHECK (
        connector_id IS NULL OR connector_id='test-readonly');
SET LOCAL ROLE everydayai_owner;
DROP FUNCTION public._mcp_validate_tool_source(),
    public.api_mcp_installations(uuid),public.api_mcp_receipt(uuid,uuid),
    public.api_mcp_change(uuid,uuid,uuid,int,text,jsonb),
    public.api_mcp_probe_material(uuid,uuid,int,text),public.api_mcp_finish(uuid,uuid,uuid,int,jsonb),
    public._mcp_admin(uuid),public._mcp_result(public.mcp_installation_requests,boolean),
    public._mcp_audit(public.mcp_installations,public.mcp_installation_requests,boolean);
DROP TABLE public.mcp_installation_requests;
DROP TABLE public.mcp_installations;
SET LOCAL ROLE everydayai;
DROP FUNCTION public._mcp_lock_identity(uuid,uuid);
RESET ROLE;
