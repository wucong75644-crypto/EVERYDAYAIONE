-- 403: managed installation preview only. No dispatch or execution grants.
-- Acquire shared row locks as the identity-table owner. This avoids granting
-- identity UPDATE privileges to the owner of the scoped application facades.
SET LOCAL ROLE everydayai;
CREATE FUNCTION public._mcp_lock_identity(p_org_id uuid, p_actor uuid)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM 1 FROM public.users u
      JOIN public.org_members m ON m.user_id=u.id
      JOIN public.organizations o ON o.id=m.org_id
     WHERE u.id=p_actor AND o.id=p_org_id AND u.status::text='active'
       AND o.status='active' AND m.status='active' AND m.role IN ('admin','owner')
     FOR SHARE OF u,m,o;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
END $$;
REVOKE ALL ON FUNCTION public._mcp_lock_identity(uuid,uuid)
FROM PUBLIC,everydayai_runtime,everydayai_wecom_runtime,everydayai_worker,everydayai_sync;
GRANT EXECUTE ON FUNCTION public._mcp_lock_identity(uuid,uuid) TO everydayai_owner;

CREATE TABLE public.mcp_installations (
    instance_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id uuid NOT NULL REFERENCES public.organizations(id),
    profile_id text NOT NULL CHECK (profile_id ~ '^[a-z][a-z0-9_-]{0,62}$' AND profile_id <> 'test-readonly'),
    profile_version text NOT NULL CHECK (profile_version ~ '^[0-9a-f]{64}$'),
    revision int NOT NULL DEFAULT 1 CHECK (revision>0),
    credential_version int NOT NULL DEFAULT 0 CHECK (credential_version>=0),
    credential_actor uuid REFERENCES public.users(id),
    secret_id uuid UNIQUE REFERENCES public.secret_records(id),
    enabled boolean NOT NULL DEFAULT false,
    removed boolean NOT NULL DEFAULT false,
    health text NOT NULL DEFAULT 'untested' CHECK (health IN ('untested','checking','connected','error')),
    snapshot_digest text CHECK (snapshot_digest ~ '^[0-9a-f]{64}$'),
    tools jsonb NOT NULL DEFAULT '[]',
    approved jsonb NOT NULL DEFAULT '[]',
    UNIQUE (org_id,instance_id),
    CHECK ((secret_id IS NULL)=(credential_actor IS NULL)),
    CHECK (NOT removed OR secret_id IS NULL),
    CHECK (NOT enabled OR secret_id IS NOT NULL)
);
CREATE UNIQUE INDEX mcp_profile_active ON public.mcp_installations(org_id,profile_id) WHERE NOT removed;
CREATE TABLE public.mcp_installation_requests (
    org_id uuid NOT NULL,
    actor_id uuid NOT NULL REFERENCES public.users(id),
    request_id uuid NOT NULL,
    instance_id uuid NOT NULL,
    action text NOT NULL,
    expected_revision int NOT NULL,
    revision int NOT NULL,
    profile_version text NOT NULL,
    fingerprint text,
    input_hash bytea NOT NULL,
    pending boolean NOT NULL,
    PRIMARY KEY(org_id,actor_id,request_id),
    FOREIGN KEY(org_id,instance_id) REFERENCES public.mcp_installations(org_id,instance_id)
);
CREATE UNIQUE INDEX mcp_one_check ON public.mcp_installation_requests(instance_id) WHERE pending;
RESET ROLE;
ALTER TABLE public.mcp_installations OWNER TO everydayai_owner;
ALTER TABLE public.mcp_installation_requests OWNER TO everydayai_owner;
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.mcp_installations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.mcp_installations FORCE ROW LEVEL SECURITY;
ALTER TABLE public.mcp_installation_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.mcp_installation_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY mcp_instances_owner ON public.mcp_installations TO everydayai_owner
    USING (current_user='everydayai_owner') WITH CHECK (current_user='everydayai_owner');
CREATE POLICY mcp_requests_owner ON public.mcp_installation_requests TO everydayai_owner
    USING (current_user='everydayai_owner') WITH CHECK (current_user='everydayai_owner');
REVOKE ALL ON public.mcp_installations, public.mcp_installation_requests
FROM PUBLIC,everydayai,everydayai_runtime,everydayai_wecom_runtime,everydayai_worker,everydayai_sync;

CREATE FUNCTION public._mcp_admin(p_org_id uuid)
RETURNS uuid LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE actor uuid := public.mcp_application_actor_user_id();
BEGIN
    PERFORM public._assert_mcp_application_actor(p_org_id,true);
    PERFORM public._mcp_lock_identity(p_org_id,actor);
    RETURN actor;
END $$;

CREATE FUNCTION public.api_mcp_installations(p_org_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE actor uuid := public._mcp_admin(p_org_id);
BEGIN
    RETURN jsonb_build_object('instances',coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'instance_id',instance_id,'profile_id',profile_id,'profile_version',profile_version,
            'revision',revision,'credential_version',credential_version,
            'credential_configured',secret_id IS NOT NULL,
            'credential_mine',coalesce(credential_actor=actor,false),
            'enabled',enabled,'removed',removed,'health',health,
            'snapshot_digest',CASE WHEN credential_actor=actor THEN snapshot_digest END,
            'tools',CASE WHEN credential_actor=actor THEN tools ELSE '[]'::jsonb END,
            'approved',CASE WHEN credential_actor=actor THEN approved ELSE '[]'::jsonb END
        ) ORDER BY removed,profile_id,instance_id)
        FROM public.mcp_installations WHERE org_id=p_org_id
    ),'[]'::jsonb));
END $$;

CREATE FUNCTION public._mcp_result(r public.mcp_installation_requests, replayed boolean)
RETURNS jsonb LANGUAGE sql SET search_path=pg_catalog AS $$
    SELECT jsonb_build_object('action',r.action,'instance_id',r.instance_id,
           'revision',r.revision,'pending',r.pending,'replayed',replayed)
$$;

CREATE FUNCTION public.api_mcp_receipt(p_org_id uuid,p_request_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE actor uuid := public._mcp_admin(p_org_id);
BEGIN
    RETURN coalesce((SELECT public._mcp_result(r,true) || jsonb_build_object(
        'expected_revision',expected_revision,'fingerprint',fingerprint,'profile_version',profile_version)
        FROM public.mcp_installation_requests r
        WHERE org_id=p_org_id AND actor_id=actor AND request_id=p_request_id),'{}'::jsonb);
END $$;

CREATE FUNCTION public.api_mcp_probe_material(p_org_id uuid,p_instance_id uuid,p_revision int,p_profile_version text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    actor uuid := public._mcp_admin(p_org_id);
    material jsonb;
BEGIN
    SELECT jsonb_build_object('credential_version',i.credential_version,'envelope',jsonb_build_object(
        'payload_ciphertext',s.payload_ciphertext,'wrapped_dek',s.wrapped_dek,
        'kek_version',s.kek_version,'payload_version',s.payload_version))
      INTO material FROM public.mcp_installations i
      JOIN public.secret_records s ON i.secret_id=s.id
     WHERE i.org_id=p_org_id AND i.instance_id=p_instance_id AND i.credential_actor=actor
       AND i.revision=p_revision AND i.profile_version=p_profile_version
       AND NOT i.removed AND i.health='checking'
       AND s.status='active' AND s.scope_kind='user' AND s.user_id=actor
       AND s.secret_name='mcp.'||i.org_id::text||'.'||i.instance_id::text
       AND s.payload_version=i.credential_version AND (s.expires_at IS NULL OR s.expires_at>clock_timestamp())
     FOR SHARE OF i,s;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
    RETURN material;
END $$;

CREATE FUNCTION public._mcp_audit(i public.mcp_installations,r public.mcp_installation_requests,finished boolean)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF i.org_id IS DISTINCT FROM r.org_id OR i.instance_id IS DISTINCT FROM r.instance_id
       OR i.revision IS DISTINCT FROM r.revision OR i.profile_version IS DISTINCT FROM r.profile_version
       OR r.actor_id IS DISTINCT FROM public.mcp_application_actor_user_id() THEN
        RAISE insufficient_privilege;
    END IF;
    INSERT INTO public.governance_audit_log(org_id,actor_id,authority,action,target_kind,target_key,request_id,metadata)
    VALUES(i.org_id,r.actor_id,public._assert_mcp_application_actor(i.org_id,true),
        'mcp_installation.'||r.action||CASE WHEN finished THEN '.finish' ELSE '' END,
        'mcp_installation',i.instance_id::text,r.request_id::text,
        jsonb_build_object('profile_id',i.profile_id,'profile_version',i.profile_version,
        'revision',i.revision,'credential_version',i.credential_version,'health',i.health,
        'enabled',i.enabled,'snapshot_digest',i.snapshot_digest,'approved',i.approved));
END $$;

CREATE FUNCTION public.api_mcp_change(p_org_id uuid,p_request_id uuid,p_instance_id uuid,
    p_expected_revision int,p_action text,p_data jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    actor uuid := public._mcp_admin(p_org_id);
    i public.mcp_installations;
    r public.mcp_installation_requests;
    envelope jsonb := p_data->'envelope';
    input_digest bytea;
BEGIN
    IF p_request_id IS NULL OR p_expected_revision IS NULL OR p_action IS NULL
       OR jsonb_typeof(p_data) IS DISTINCT FROM 'object'
       OR p_action NOT IN ('install','rotate','revoke','disable','uninstall','probe','discover','enable','approve')
    THEN RAISE invalid_parameter_value; END IF;
    -- Rotate uses a request-bound keyed fingerprint, never random envelope bytes.
    input_digest := sha256(convert_to(jsonb_build_array(p_instance_id,p_expected_revision,p_action,
        CASE WHEN p_action='rotate' THEN p_data-'envelope' ELSE p_data END)::text,'UTF8'));
    PERFORM pg_advisory_xact_lock(hashtextextended(p_org_id::text||actor::text||p_request_id::text,403));
    SELECT * INTO r FROM public.mcp_installation_requests
     WHERE org_id=p_org_id AND actor_id=actor AND request_id=p_request_id;
    IF FOUND THEN
        IF r.input_hash<>input_digest THEN RAISE serialization_failure; END IF;
        RETURN public._mcp_result(r,true);
    END IF;

    IF p_action='install' THEN
        IF p_instance_id IS NOT NULL OR p_expected_revision<>0
           OR p_data-ARRAY['profile_id','profile_version'] <> '{}'::jsonb
           OR jsonb_typeof(p_data->'profile_id') IS DISTINCT FROM 'string'
           OR jsonb_typeof(p_data->'profile_version') IS DISTINCT FROM 'string'
        THEN RAISE invalid_parameter_value; END IF;
        INSERT INTO public.mcp_installations(org_id,profile_id,profile_version)
        VALUES(p_org_id,p_data->>'profile_id',p_data->>'profile_version')
        ON CONFLICT DO NOTHING RETURNING * INTO i;
        IF NOT FOUND THEN RAISE serialization_failure; END IF;
    ELSE
        SELECT * INTO i FROM public.mcp_installations
         WHERE org_id=p_org_id AND instance_id=p_instance_id FOR UPDATE;
        IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
        IF i.removed OR i.revision<>p_expected_revision THEN RAISE serialization_failure; END IF;
        IF p_action NOT IN ('revoke','disable','uninstall') AND
           (p_data->>'profile_version') IS DISTINCT FROM i.profile_version
        THEN RAISE serialization_failure; END IF;
        IF p_action IN ('probe','discover','approve','enable') AND i.credential_actor IS DISTINCT FROM actor
        THEN RAISE insufficient_privilege; END IF;
        IF p_action IN ('enable','approve') AND i.health<>'connected' THEN RAISE serialization_failure; END IF;
        UPDATE public.mcp_installation_requests SET pending=false
         WHERE instance_id=i.instance_id AND pending RETURNING * INTO r;
        -- A superseded discovery left the remote definition set unknown.
        -- Keep its last full tool list for comparison only, never for approval.
        IF FOUND AND r.action='discover' THEN
            i.enabled := false;
            i.snapshot_digest := NULL;
            i.approved := '[]';
        END IF;
        IF p_action IN ('rotate','revoke','uninstall') THEN
            UPDATE public.secret_records SET status='revoked',updated_at=now(),updated_by=actor
             WHERE id=i.secret_id AND status='active';
            i.credential_version := i.credential_version+1;
            i.secret_id := NULL;
            i.credential_actor := NULL;
            i.enabled := false;
            i.removed := p_action='uninstall';
            i.health := 'untested';
            i.snapshot_digest := NULL;
            i.tools := '[]';
            i.approved := '[]';
            IF p_action='rotate' THEN
                IF jsonb_typeof(envelope) IS DISTINCT FROM 'object'
                   OR envelope->'payload_version' IS DISTINCT FROM to_jsonb(i.credential_version)
                   OR jsonb_typeof(envelope->'wrapped_dek') IS DISTINCT FROM 'string'
                   OR jsonb_typeof(envelope->'payload_ciphertext') IS DISTINCT FROM 'string'
                   OR jsonb_typeof(envelope->'kek_version') IS DISTINCT FROM 'string'
                   OR coalesce(p_data->>'fingerprint','') !~ '^[0-9a-f]{64}$'
                THEN RAISE invalid_parameter_value; END IF;
                i.credential_actor := actor;
                INSERT INTO public.secret_records(scope_kind,user_id,secret_name,payload_ciphertext,
                    wrapped_dek,kek_version,payload_version,created_by,updated_by)
                VALUES('user',actor,'mcp.'||p_org_id::text||'.'||p_instance_id::text,
                    envelope->>'payload_ciphertext',envelope->>'wrapped_dek',envelope->>'kek_version',
                    i.credential_version,actor,actor) RETURNING id INTO i.secret_id;
            END IF;
        ELSIF p_action='disable' THEN
            i.enabled := false;
            i.health := 'untested';
            i.approved := '[]';
            i.tools := '[]';
            i.snapshot_digest := NULL;
        ELSIF p_action='enable' THEN
            IF i.approved='[]'::jsonb THEN RAISE serialization_failure; END IF;
            i.enabled := true;
        ELSIF p_action='approve' THEN
            IF i.snapshot_digest IS NULL OR i.snapshot_digest IS DISTINCT FROM (p_data->>'snapshot_digest')
               OR jsonb_typeof(p_data->'digests') IS DISTINCT FROM 'array'
            THEN RAISE serialization_failure; END IF;
            IF EXISTS (SELECT FROM jsonb_array_elements(p_data->'digests') a
                       WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(i.tools) t WHERE t->'digest'=a))
               OR (SELECT count(DISTINCT a) FROM jsonb_array_elements(p_data->'digests') a)
                   <>jsonb_array_length(p_data->'digests')
            THEN RAISE invalid_parameter_value; END IF;
            i.approved := p_data->'digests';
            IF i.approved='[]'::jsonb THEN i.enabled := false; END IF;
        ELSE
            i.health := 'checking';
        END IF;
        UPDATE public.mcp_installations SET revision=i.revision+1,
            credential_version=i.credential_version,credential_actor=i.credential_actor,
            secret_id=i.secret_id,enabled=i.enabled,removed=i.removed,health=i.health,
            snapshot_digest=i.snapshot_digest,tools=i.tools,approved=i.approved
         WHERE instance_id=i.instance_id RETURNING * INTO i;
    END IF;
    INSERT INTO public.mcp_installation_requests(org_id,actor_id,request_id,instance_id,action,
        expected_revision,revision,profile_version,fingerprint,input_hash,pending)
    VALUES(p_org_id,actor,p_request_id,i.instance_id,p_action,p_expected_revision,i.revision,i.profile_version,
        CASE WHEN p_action='rotate' THEN p_data->>'fingerprint' END,input_digest,
        p_action IN ('probe','discover')) RETURNING * INTO r;
    PERFORM public._mcp_audit(i,r,false);
    RETURN public._mcp_result(r,false);
END $$;

CREATE FUNCTION public.api_mcp_finish(p_org_id uuid,p_request_id uuid,p_instance_id uuid,p_revision int,p_data jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    actor uuid := public._mcp_admin(p_org_id);
    i public.mcp_installations;
    r public.mcp_installation_requests;
BEGIN
    SELECT * INTO i FROM public.mcp_installations
     WHERE org_id=p_org_id AND instance_id=p_instance_id FOR UPDATE;
    IF NOT FOUND OR i.credential_actor IS DISTINCT FROM actor THEN RAISE insufficient_privilege; END IF;
    SELECT * INTO r FROM public.mcp_installation_requests
     WHERE org_id=p_org_id AND actor_id=actor AND request_id=p_request_id
       AND instance_id=p_instance_id AND pending AND revision=p_revision;
    IF NOT FOUND OR i.health<>'checking' OR i.revision<>p_revision THEN RAISE serialization_failure; END IF;
    i.health := p_data->>'health';
    IF i.health IS NULL OR i.health NOT IN ('connected','error') THEN RAISE invalid_parameter_value; END IF;
    IF i.health='error' THEN
        i.enabled := false;
        IF r.action='discover' THEN
            i.snapshot_digest := NULL;
            i.approved := '[]';
        END IF;
    ELSIF r.action='discover' THEN
        IF jsonb_typeof(p_data->'tools') IS DISTINCT FROM 'array' OR
           coalesce(p_data->>'snapshot_digest','') !~ '^[0-9a-f]{64}$'
        THEN RAISE invalid_parameter_value; END IF;
        IF EXISTS (SELECT FROM jsonb_array_elements(p_data->'tools') t
                   WHERE coalesce(t->>'digest','') !~ '^[0-9a-f]{64}$'
                      OR coalesce(t->>'name','')='' OR coalesce(t->>'remote_name','')='')
           OR (SELECT count(DISTINCT t->>'digest')<>count(*) OR count(DISTINCT t->>'name')<>count(*)
                   OR count(DISTINCT t->>'remote_name')<>count(*) FROM jsonb_array_elements(p_data->'tools') t)
        THEN RAISE invalid_parameter_value; END IF;
        -- Carry forward approval only for completely unchanged, still present definitions.
        SELECT coalesce(jsonb_agg(t->'digest'),'[]') INTO i.approved
          FROM jsonb_array_elements(i.tools) t WHERE i.approved ? (t->>'digest')
           AND EXISTS (SELECT FROM jsonb_array_elements(p_data->'tools') n WHERE n=t);
        IF i.approved='[]'::jsonb THEN i.enabled := false; END IF;
        i.tools := p_data->'tools';
        i.snapshot_digest := p_data->>'snapshot_digest';
    END IF;
    UPDATE public.mcp_installations SET revision=i.revision+1,health=i.health,enabled=i.enabled,
        tools=i.tools,snapshot_digest=i.snapshot_digest,approved=i.approved
     WHERE instance_id=i.instance_id RETURNING * INTO i;
    UPDATE public.mcp_installation_requests SET revision=i.revision,pending=false
     WHERE org_id=p_org_id AND actor_id=actor AND request_id=p_request_id RETURNING * INTO r;
    PERFORM public._mcp_audit(i,r,true);
    RETURN public._mcp_result(r,false);
END $$;

-- Do not grant direct access to the installation registry to audit writers.
CREATE FUNCTION public._mcp_validate_tool_source()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_OP='UPDATE' AND OLD.connector_id IS NOT NULL AND OLD.connector_id<>'test-readonly'
    THEN RAISE check_violation; END IF;
    IF NEW.connector_id IS NULL OR NEW.connector_id='test-readonly' THEN RETURN NEW; END IF;
    IF TG_OP='UPDATE' THEN RAISE check_violation; END IF;
    IF public.mcp_application_org_id()::text IS DISTINCT FROM NEW.org_id
       OR public._mcp_admin(public.mcp_application_org_id())::text IS DISTINCT FROM NEW.user_id
    THEN RAISE insufficient_privilege; END IF;
    PERFORM 1 FROM public.mcp_installations i
      CROSS JOIN LATERAL jsonb_array_elements(i.tools) t
     WHERE i.instance_id::text=NEW.connector_id AND i.org_id::text=NEW.org_id
       AND i.enabled AND i.snapshot_digest IS NOT NULL
       AND i.credential_actor::text=NEW.user_id AND NOT i.removed AND i.health='connected'
       AND t->>'name'=NEW.tool_name AND t->>'remote_name'=NEW.remote_tool_name
       AND t->>'digest'=NEW.capability AND i.approved ? NEW.capability
     FOR SHARE OF i;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public._mcp_validate_tool_source(),
    public._mcp_admin(uuid),public._mcp_result(public.mcp_installation_requests,boolean),
    public._mcp_audit(public.mcp_installations,public.mcp_installation_requests,boolean),
    public.api_mcp_installations(uuid), public.api_mcp_receipt(uuid,uuid),
    public.api_mcp_change(uuid,uuid,uuid,int,text,jsonb),
    public.api_mcp_probe_material(uuid,uuid,int,text),public.api_mcp_finish(uuid,uuid,uuid,int,jsonb)
FROM PUBLIC,everydayai,everydayai_runtime,everydayai_wecom_runtime,everydayai_worker,everydayai_sync;
GRANT EXECUTE ON FUNCTION public.api_mcp_installations(uuid), public.api_mcp_receipt(uuid,uuid),
    public.api_mcp_change(uuid,uuid,uuid,int,text,jsonb),
    public.api_mcp_probe_material(uuid,uuid,int,text),public.api_mcp_finish(uuid,uuid,uuid,int,jsonb),
    public._mcp_validate_tool_source() TO everydayai;
SET LOCAL ROLE everydayai;
ALTER TABLE public.tool_audit_log DROP CONSTRAINT tool_audit_mcp_connector_allowlist,
    ADD CONSTRAINT tool_audit_mcp_connector_allowlist CHECK (
        connector_id IS NULL OR connector_id='test-readonly'
        OR (connector_id ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
            AND capability IS NOT NULL AND remote_tool_name IS NOT NULL));
CREATE TRIGGER mcp_validate_tool_source BEFORE INSERT OR UPDATE ON public.tool_audit_log
FOR EACH ROW EXECUTE FUNCTION public._mcp_validate_tool_source();
SET LOCAL ROLE everydayai_owner;
REVOKE EXECUTE ON FUNCTION public._mcp_validate_tool_source() FROM everydayai;
RESET ROLE;
