-- 404: read-only runtime recheck. No change to installation management privileges.
SET LOCAL ROLE everydayai_owner;
CREATE FUNCTION public.api_mcp_read_material(
    p_org_id uuid, p_instance_id uuid, p_revision int, p_profile_version text,
    p_credential_version int, p_snapshot_digest text, p_tool_digest text,
    p_tool_name text, p_remote_name text, p_include_material boolean
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    actor uuid;
    installation public.mcp_installations%ROWTYPE;
    expiry timestamptz;
    result jsonb;
BEGIN
    IF p_org_id IS NULL OR p_instance_id IS NULL OR p_revision IS NULL
       OR p_profile_version IS NULL OR p_credential_version IS NULL
       OR p_snapshot_digest IS NULL OR p_tool_digest IS NULL
       OR p_tool_name IS NULL OR p_remote_name IS NULL OR p_include_material IS NULL
    THEN RAISE insufficient_privilege; END IF;

    -- Order matches 403 changes: active identity, installation, personal secret.
    actor := public._mcp_admin(p_org_id);
    SELECT i.* INTO installation FROM public.mcp_installations i
     WHERE i.org_id=p_org_id AND i.instance_id=p_instance_id AND i.credential_actor=actor
       AND NOT i.removed AND i.enabled AND i.health='connected'
       AND i.revision=p_revision AND i.profile_version=p_profile_version
       AND i.credential_version=p_credential_version AND i.snapshot_digest=p_snapshot_digest
       AND jsonb_typeof(i.approved)='array' AND i.approved ? p_tool_digest
       AND jsonb_typeof(i.tools)='array'
     FOR SHARE OF i;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;

    -- Reject even partially colliding identities rather than selecting the first match.
    IF NOT (SELECT count(*)=1 AND count(*) FILTER (WHERE
               t->'digest'=to_jsonb(p_tool_digest) AND t->'name'=to_jsonb(p_tool_name)
               AND t->'remote_name'=to_jsonb(p_remote_name))=1
              FROM jsonb_array_elements(installation.tools) AS entry(t)
             WHERE t->>'digest'=p_tool_digest OR t->>'name'=p_tool_name
                OR t->>'remote_name'=p_remote_name)
    THEN RAISE insufficient_privilege; END IF;

    SELECT s.expires_at, jsonb_build_object('credential_version',installation.credential_version)
           || CASE WHEN p_include_material THEN jsonb_build_object('envelope',jsonb_build_object(
               'payload_ciphertext',s.payload_ciphertext,'wrapped_dek',s.wrapped_dek,
               'kek_version',s.kek_version,'payload_version',s.payload_version))
              ELSE '{}'::jsonb END
      INTO expiry,result FROM public.secret_records s
     WHERE s.id=installation.secret_id AND s.status='active'
       AND s.scope_kind='user' AND s.user_id=actor AND s.org_id IS NULL
       AND s.secret_name='mcp.'||p_org_id::text||'.'||p_instance_id::text
       AND s.payload_version=p_credential_version
     FOR SHARE OF s;
    -- A lock wait can outlast a valid credential.
    IF NOT FOUND OR expiry <= clock_timestamp() THEN RAISE insufficient_privilege; END IF;
    RETURN result;
END $$;

REVOKE ALL ON FUNCTION public.api_mcp_read_material(uuid,uuid,int,text,int,text,text,text,text,boolean)
FROM PUBLIC,everydayai,everydayai_runtime,everydayai_wecom_runtime,everydayai_worker,everydayai_sync;
GRANT EXECUTE ON FUNCTION public.api_mcp_read_material(uuid,uuid,int,text,int,text,text,text,text,boolean)
TO everydayai;
RESET ROLE;
