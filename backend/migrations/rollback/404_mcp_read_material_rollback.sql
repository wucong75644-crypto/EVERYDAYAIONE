-- Remove only the runtime facade. Preserve installations, credentials and audit history.
SET LOCAL ROLE everydayai_owner;
DROP FUNCTION public.api_mcp_read_material(uuid,uuid,int,text,int,text,text,text,text,boolean);
RESET ROLE;
