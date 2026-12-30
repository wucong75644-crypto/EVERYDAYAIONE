-- An approval is not a grant to replay. Persist its consumption in the
-- original event; operation_id and native_invocation_id remain the send gate.
SET LOCAL ROLE everydayai;
ALTER TABLE public.conversation_control_events ADD COLUMN mcp_consumed_at timestamptz;
ALTER TABLE public.agent_task_native_writes DROP CONSTRAINT agent_task_native_writes_domain_check,
    ADD CONSTRAINT agent_task_native_writes_domain_check CHECK(domain IN ('erp','file','video','mcp'));
CREATE UNIQUE INDEX mcp_one_dispatch_per_approval ON public.agent_task_native_writes
    (owner_task_id,(intent->>'approval_id')) WHERE domain='mcp';

CREATE FUNCTION public.guard_mcp_approval() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF (NEW.mcp_consumed_at IS NOT NULL AND current_user <> 'everydayai_owner'
        AND (TG_OP='INSERT' OR OLD.mcp_consumed_at IS NULL))
       OR (TG_OP='UPDATE' AND (OLD.mcp_consumed_at IS NOT NULL OR (OLD.event_type='approval_result' AND OLD.payload ? 'mcp'))
           AND (NEW.payload IS DISTINCT FROM OLD.payload OR NEW.task_id IS DISTINCT FROM OLD.task_id
             OR NEW.conversation_id IS DISTINCT FROM OLD.conversation_id
             OR NEW.event_type IS DISTINCT FROM OLD.event_type OR NEW.turn_id IS DISTINCT FROM OLD.turn_id
             OR NEW.dedupe_key IS DISTINCT FROM OLD.dedupe_key
             OR (OLD.mcp_consumed_at IS NOT NULL AND NEW.mcp_consumed_at IS DISTINCT FROM OLD.mcp_consumed_at)))
    THEN RAISE insufficient_privilege; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER mcp_approval_guard BEFORE INSERT OR UPDATE ON public.conversation_control_events
FOR EACH ROW EXECUTE FUNCTION public.guard_mcp_approval();

-- No generic record RPC or application DML can insert, change, or erase a
-- managed dispatch. Protect both sides of a domain change.
CREATE FUNCTION public.guard_mcp_native_write() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF current_user <> 'everydayai_owner' AND (NEW.domain='mcp' OR OLD.domain='mcp')
    THEN RAISE insufficient_privilege; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER mcp_native_guard BEFORE INSERT OR UPDATE OR DELETE ON public.agent_task_native_writes
FOR EACH ROW EXECUTE FUNCTION public.guard_mcp_native_write();
REVOKE ALL ON FUNCTION public.guard_mcp_native_write(),public.guard_mcp_approval() FROM PUBLIC;
GRANT SELECT,INSERT,UPDATE ON public.agent_task_native_writes TO everydayai_owner;

-- Keep 364's revision gate in force for the owner facade too. Its dependencies
-- include private checkpoint and steer readers. Do not grant those to the facade.
CREATE OR REPLACE FUNCTION public.guard_agent_task_revision_dispatch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE s public.agent_task_states%ROWTYPE; op jsonb;
BEGIN
    IF TG_RELID <> 'public.agent_task_native_writes'::regclass OR TG_OP <> 'UPDATE'
    THEN RAISE insufficient_privilege; END IF;
    IF NEW.phase='dispatched' AND OLD.phase='prepared' THEN
        SELECT * INTO s FROM public.agent_task_states WHERE owner_task_id=NEW.owner_task_id FOR SHARE;
        SELECT value INTO op FROM jsonb_array_elements(s.state->'operations') WHERE value->>'id'=NEW.operation_id;
        IF s.root_task_id IS NOT NULL AND s.state->>'image_binding_version'='3'
           AND (jsonb_array_length(public.agent_task_unreviewed_changes(s.root_task_id))>0
             OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(s.state->'steps') step WHERE step->>'id'=op->>'step_id'))
        THEN RAISE EXCEPTION 'TASK_USER_CHANGE_REVIEW_REQUIRED' USING ERRCODE='42501'; END IF;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.guard_agent_task_revision_dispatch() FROM PUBLIC;

-- Lock the task and its single authoritative operation using the existing
-- scoped result reader (also covers a successor worker in the same family).
CREATE FUNCTION public._mcp_lock_operation(p_task_id uuid,p_execution_token uuid,p_operation_id text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE t public.tasks%ROWTYPE; s public.agent_task_states%ROWTYPE;
    op jsonb; checked jsonb; cp jsonb;
BEGIN
    SELECT * INTO t FROM public.tasks WHERE id=p_task_id FOR UPDATE;
    IF NOT FOUND OR p_execution_token IS NULL OR t.execution_token IS DISTINCT FROM p_execution_token
       OR t.org_id IS NULL OR t.status IS DISTINCT FROM 'running' OR t.lease_expires_at IS NULL
       OR t.lease_expires_at<=clock_timestamp() OR NOT EXISTS(
            SELECT 1 FROM public.conversations c WHERE c.id=t.conversation_id AND c.org_id=t.org_id
                AND c.scope_type='user' AND c.user_id=t.user_id)
    THEN RAISE insufficient_privilege; END IF;
    SELECT * INTO STRICT s FROM public.agent_task_states WHERE owner_task_id=t.id FOR UPDATE;
    checked:=public.read_agent_task_effect_result(t.id,p_execution_token,s.root_task_id,s.revision,p_operation_id);
    IF checked->>'outcome' IS DISTINCT FROM 'found' OR s.state->>'image_binding_version' IS DISTINCT FROM '3'
       OR s.state->'model_directed' IS DISTINCT FROM 'true'::jsonb
    THEN RAISE insufficient_privilege; END IF;
    SELECT value INTO STRICT op FROM jsonb_array_elements(s.state->'operations') WHERE value->>'id'=p_operation_id;
    SELECT state INTO cp FROM public.conversation_turn_checkpoints WHERE task_id=t.id FOR UPDATE;
    IF cp->'_task_execution' IS DISTINCT FROM s.state OR (op->>'capability' ~ '^mcp[.]write[.]d[0-9a-f]{64}$') IS NOT TRUE
       OR (op->>'status'='reserved' AND op->>'owner_task_id'=t.id::text AND NOT EXISTS(
            SELECT 1 FROM jsonb_array_elements(s.state->'call_bindings') b
             WHERE b->>'call_id'=op->>'invocation_id' AND b->>'step_id'=op->>'step_id'
               AND b->>'tool_name'=op->>'tool_name'
               AND COALESCE((SELECT r->>'arguments_sha256' FROM jsonb_array_elements(s.state->'resolved_call_bindings') r
                    WHERE r->>'call_id'=b->>'call_id'),b->>'arguments_sha256')=op->>'arguments_sha256'))
    THEN RAISE insufficient_privilege; END IF;
    RETURN jsonb_build_object('operation',op,'native_id',checked#>'{record,id}',
        'root',s.root_task_id,'revision',s.revision,'current_input',
        jsonb_array_length(public.agent_task_unreviewed_changes(s.root_task_id))=0
        AND EXISTS(SELECT 1 FROM jsonb_array_elements(s.state->'steps') step WHERE step->>'id'=op->>'step_id')
        AND NOT coalesce(s.state->'retired_call_steps' ? (op->>'step_id'),false)
        AND EXISTS(SELECT 1 FROM jsonb_array_elements(s.state->'call_bindings') b
                    WHERE b->>'call_id'=op->>'invocation_id' AND b->>'step_id'=op->>'step_id'
                      AND b->>'input_sha256'=public.agent_task_direct_input_hash(cp)));
END $$;
REVOKE ALL ON FUNCTION public._mcp_lock_operation(uuid,uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public._mcp_lock_operation(uuid,uuid,text) TO everydayai_owner;
RESET ROLE;

SET LOCAL ROLE everydayai_owner;
-- Stored binding always comes from the platform. Verify the complete pair
-- against one live installation without consulting any read grant or probe.
CREATE FUNCTION public._mcp_write_access(b jsonb,material boolean)
RETURNS jsonb LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE actor uuid:=public._mcp_admin((b->>'org_id')::uuid);
    i public.mcp_installations%ROWTYPE; w jsonb; q jsonb; expiry timestamptz; result jsonb;
BEGIN
    SELECT * INTO STRICT i FROM public.mcp_installations
     WHERE org_id=(b->>'org_id')::uuid AND instance_id=(b->>'instance_id')::uuid
       AND enabled AND NOT removed AND health='connected' AND credential_actor=actor
       AND snapshot_digest IS NOT NULL AND jsonb_typeof(approved)='array'
       AND approved ? (b->>'digest') AND approved ? (b->>'status_digest')
     FOR SHARE;
    SELECT t INTO STRICT w FROM jsonb_array_elements(i.tools) t
     WHERE t->>'digest'=b->>'digest' OR t->>'name'=b->>'name' OR t->>'remote_name'=b->>'remote_name';
    SELECT t INTO STRICT q FROM jsonb_array_elements(i.tools) t
     WHERE t->>'digest'=b->>'status_digest' OR t->>'name'=b->>'status_name' OR t->>'remote_name'=b->>'status_remote_name';
    IF b IS DISTINCT FROM jsonb_build_object('org_id',i.org_id,'user_id',actor,'instance_id',i.instance_id,
         'profile_id',i.profile_id,'profile_version',i.profile_version,'credential_version',i.credential_version,
         'revision',i.revision,'snapshot_digest',i.snapshot_digest,'contract','operation-v1',
         'digest',w->'digest','name',w->'name','remote_name',w->'remote_name',
         'status_digest',q->'digest','status_name',q->'name','status_remote_name',q->'remote_name')
       OR w->'annotations' @> '{"readOnlyHint":false,"idempotentHint":true}' IS NOT TRUE
       OR q#>'{annotations,readOnlyHint}' IS DISTINCT FROM 'true'::jsonb
       OR q#>'{annotations,destructiveHint}'='true'::jsonb
       OR q->'input_schema' IS DISTINCT FROM '{"type":"object","properties":{"operation_id":{"type":"string"}},"required":["operation_id"],"additionalProperties":false}'::jsonb
    THEN RAISE insufficient_privilege; END IF;
    SELECT s.expires_at,jsonb_build_object('credential_version',i.credential_version)
        || CASE WHEN material THEN jsonb_build_object('envelope',jsonb_build_object(
            'payload_ciphertext',s.payload_ciphertext,'wrapped_dek',s.wrapped_dek,
            'kek_version',s.kek_version,'payload_version',s.payload_version))
            ELSE '{}'::jsonb END
      INTO expiry,result FROM public.secret_records s
     WHERE s.id=i.secret_id AND s.status='active' AND s.scope_kind='user'
       AND s.user_id=actor AND s.org_id IS NULL AND s.payload_version=i.credential_version
       AND s.secret_name='mcp.'||i.org_id::text||'.'||i.instance_id::text FOR SHARE;
    IF NOT FOUND OR expiry<=clock_timestamp() THEN RAISE insufficient_privilege; END IF;
    RETURN result;
END $$;

CREATE FUNCTION public.api_mcp_write_check(p_binding jsonb) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT public._mcp_write_access(p_binding,false)
$$;

-- Mirror the existing private identity fingerprints. All inputs are UUIDs,
-- integer attempt or the resulting lowercase hex (never user-provided text).
CREATE FUNCTION public._mcp_approval_identity(t public.tasks) RETURNS jsonb
LANGUAGE sql SET search_path=pg_catalog AS $$
    WITH fingerprint AS (
        SELECT encode(sha256(convert_to(replace(jsonb_build_array(t.id,t.conversation_id,t.user_id,t.org_id,t.user_id)::text,
            ', ',','),'UTF8')),'hex') AS scope
    )
    SELECT jsonb_build_object('scope',scope,'user_id',t.user_id,'turn_id',t.turn_id,
        'generation',encode(sha256(convert_to(replace(jsonb_build_array(scope,t.turn_id,t.execution_attempt,
            t.execution_token)::text,', ',','),'UTF8')),'hex')) FROM fingerprint
$$;

-- Called in consume_confirmation's transaction before the window is removed.
-- A watcher acknowledgement or a timeout close never sets this field.
CREATE FUNCTION public.consume_mcp_approval(
    p_task_id uuid,p_execution_token uuid,p_approval_id text,p_binding_digest text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE t public.tasks%ROWTYPE; win jsonb; actor uuid;
BEGIN
    actor:=public._mcp_admin(NULLIF(current_setting('app.org_id',true),'')::uuid);
    SELECT * INTO STRICT t FROM public.tasks WHERE id=p_task_id AND type='chat'
      AND user_id=actor AND org_id=NULLIF(current_setting('app.org_id',true),'')::uuid
      AND status='running' AND execution_token=p_execution_token AND execution_attempt IS NOT NULL
      AND delivery_context @> '{"actor":true}' FOR UPDATE;
    win:=t.delivery_context->'_tool_confirmation_windows'->p_approval_id;
    IF (p_approval_id ~ '^approval2:[a-zA-Z0-9_-]{32}$' AND p_binding_digest ~ '^[0-9a-f]{64}$'
        AND win->>'binding'=p_binding_digest AND win#>>'{mcp,args_hash}' ~ '^[0-9a-f]{64}$'
        AND length(win#>>'{mcp,call_id}') BETWEEN 1 AND 200
        AND win->>'generation'=public._mcp_approval_identity(t)->>'generation') IS NOT TRUE
    THEN RAISE insufficient_privilege; END IF;
    UPDATE public.conversation_control_events SET mcp_consumed_at=clock_timestamp()
     WHERE task_id=t.id AND conversation_id=t.conversation_id AND turn_id=t.turn_id
       AND event_type='approval_result' AND dedupe_key='approval:'||p_approval_id
       AND status IN ('pending','applied') AND mcp_consumed_at IS NULL
       AND payload=win||public._mcp_approval_identity(t)||jsonb_build_object('approved',true,'tool_call_id',p_approval_id);
    IF NOT FOUND OR (least(t.lease_expires_at,(win->>'expires_at')::timestamptz)>clock_timestamp()) IS NOT TRUE
       OR t.lease_expires_at IS NULL OR win->>'expires_at' IS NULL
    THEN RAISE insufficient_privilege; END IF;
    RETURN true;
END $$;

-- A handshake may discover the live contract but never acquires a send token.
-- Dispatch repeats all checks immediately before the single send claim.
CREATE FUNCTION public.api_mcp_write_material(
    p_task_id uuid,p_execution_token uuid,p_operation_id text,p_binding jsonb,p_mode text,
    p_binding_digest text DEFAULT NULL
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE t public.tasks%ROWTYPE; i public.tool_invocations%ROWTYPE;
    e public.conversation_control_events%ROWTYPE; r public.agent_task_native_writes%ROWTYPE;
    token uuid:=gen_random_uuid(); challenge uuid; checked jsonb; op jsonb; material jsonb;
BEGIN
    PERFORM public._mcp_write_access(p_binding,false);
    checked:=public._mcp_lock_operation(p_task_id,p_execution_token,p_operation_id);
    op:=checked->'operation';
    SELECT * INTO STRICT t FROM public.tasks WHERE id=p_task_id AND user_id=(p_binding->>'user_id')::uuid
       AND org_id=(p_binding->>'org_id')::uuid;
    SELECT * INTO STRICT i FROM public.tool_invocations WHERE id=(checked->>'native_id')::uuid
       AND tool_name=p_binding->>'name' AND tool_call_id=op->>'invocation_id'
       AND task_id=(op->>'owner_task_id')::uuid AND turn_id=(op->>'owner_turn_id')::uuid
       AND conversation_id=t.conversation_id AND args_hash=op->>'arguments_sha256' FOR UPDATE;
    IF op->>'capability' IS DISTINCT FROM 'mcp.write.d'||(p_binding->>'digest')
    THEN RAISE insufficient_privilege; END IF;
    challenge:=substr(encode(sha256(convert_to(token::text,'UTF8')),'hex'),1,32)::uuid;
    IF p_mode IN ('handshake','dispatch') THEN
        IF checked->'current_input' IS DISTINCT FROM 'true'::jsonb OR i.status<>'running' OR i.execution_token IS DISTINCT FROM p_execution_token
           OR i.task_id<>t.id OR i.turn_id IS DISTINCT FROM t.turn_id OR op->>'status' IS DISTINCT FROM 'reserved'
           OR EXISTS(SELECT 1 FROM public.conversation_control_events
                      WHERE task_id=t.id AND turn_id=t.turn_id AND (
                         (event_type='cancel' AND status IN ('pending','applied')) OR
                         (event_type='pause' AND status='pending')))
        THEN RAISE insufficient_privilege; END IF;
        SELECT * INTO STRICT e FROM public.conversation_control_events
         WHERE task_id=t.id AND conversation_id=t.conversation_id AND turn_id=t.turn_id
           AND event_type='approval_result' AND status IN ('pending','applied')
           AND dedupe_key='approval:'||(payload->>'tool_call_id') AND mcp_consumed_at IS NOT NULL
           AND payload @> public._mcp_approval_identity(t) AND payload->'approved'='true'::jsonb
           AND payload->>'binding'=p_binding_digest
           AND payload->'mcp'=jsonb_build_object('call_id',i.tool_call_id,'args_hash',i.args_hash,'binding',p_binding)
           AND NOT coalesce(t.delivery_context->'_tool_confirmation_windows' ? (payload->>'tool_call_id'),false)
           AND (payload->>'expires_at')::timestamptz>clock_timestamp()
         FOR UPDATE;
        IF EXISTS(SELECT 1 FROM public.agent_task_native_writes
                   WHERE operation_id=p_operation_id OR native_invocation_id=i.id
                      OR (domain='mcp' AND owner_task_id=t.id AND intent->>'approval_id'=e.payload->>'tool_call_id'))
        THEN RAISE insufficient_privilege; END IF;
        IF p_mode='dispatch' THEN
            INSERT INTO public.agent_task_native_writes(operation_id,native_invocation_id,owner_task_id,
                actor_user_id,org_id,domain,args_hash,intent,execution_token,dispatch_token)
            VALUES(p_operation_id,i.id,t.id,t.user_id,t.org_id,'mcp',i.args_hash,
                jsonb_build_object('binding',p_binding,'binding_digest',p_binding_digest,'approval_id',e.payload->>'tool_call_id'),
                p_execution_token,challenge);
            UPDATE public.agent_task_native_writes SET phase='dispatched',
                dispatch=jsonb_build_object('operation_id',p_operation_id),updated_at=clock_timestamp()
             WHERE operation_id=p_operation_id AND domain='mcp' AND phase='prepared';
            IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
        END IF;
    ELSIF p_mode='status' THEN
        UPDATE public.agent_task_native_writes SET dispatch_token=challenge,updated_at=clock_timestamp()
         WHERE operation_id=p_operation_id AND domain='mcp' AND native_invocation_id=i.id
           AND owner_task_id=i.task_id AND actor_user_id=t.user_id AND org_id=t.org_id AND args_hash=i.args_hash
           AND phase IN ('dispatched','returned') AND op->>'status' IN ('reserved','uncertain','accepted')
           AND (response IS NULL OR response->>'state'='accepted')
           AND (intent->'binding')-'revision'=p_binding-'revision'
           AND (intent#>>'{binding,revision}')::int <= (p_binding->>'revision')::int;
        IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
    ELSE RAISE insufficient_privilege; END IF;
    material:=public._mcp_write_access(p_binding,true);
    IF t.lease_expires_at<=clock_timestamp()
       OR (p_mode IN ('handshake','dispatch') AND (e.payload->>'expires_at')::timestamptz<=clock_timestamp())
    THEN RAISE insufficient_privilege; END IF;
    IF p_mode='handshake' THEN RETURN material; END IF;
    RETURN material||jsonb_build_object('dispatch_token',token);
END $$;

-- A challenge is single use, never recoverable by reading the journal.
CREATE FUNCTION public.api_mcp_write_response(
    p_operation_id text,p_dispatch_token uuid,p_state text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE actor uuid:=public._mcp_admin(NULLIF(current_setting('app.org_id',true),'')::uuid);
BEGIN
    UPDATE public.agent_task_native_writes SET phase='returned',updated_at=clock_timestamp(),
           dispatch_token=gen_random_uuid(),response=jsonb_build_object('operation_id',p_operation_id,'state',p_state)
     WHERE domain='mcp' AND operation_id=p_operation_id AND actor_user_id=actor
       AND org_id=NULLIF(current_setting('app.org_id',true),'')::uuid
       AND phase IN ('dispatched','returned') AND (response IS NULL OR response->>'state'='accepted')
       AND dispatch_token=substr(encode(sha256(convert_to(p_dispatch_token::text,'UTF8')),'hex'),1,32)::uuid
       AND p_state IN ('accepted','completed','failed');
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
    RETURN jsonb_build_object('outcome','recorded');
END $$;

REVOKE ALL ON FUNCTION public._mcp_write_access(jsonb,boolean),public._mcp_approval_identity(public.tasks),
    public.api_mcp_write_check(jsonb),public.consume_mcp_approval(uuid,uuid,text,text),
    public.api_mcp_write_material(uuid,uuid,text,jsonb,text,text),public.api_mcp_write_response(text,uuid,text)
FROM PUBLIC,everydayai,everydayai_runtime,everydayai_worker,everydayai_sync,everydayai_wecom_runtime;
GRANT EXECUTE ON FUNCTION public.api_mcp_write_check(jsonb),public.consume_mcp_approval(uuid,uuid,text,text),
    public.api_mcp_write_material(uuid,uuid,text,jsonb,text,text),public.api_mcp_write_response(text,uuid,text)
TO everydayai;
RESET ROLE;

SET LOCAL ROLE everydayai;
-- 341 completes a reservation before writing its ledger. Managed writes must
-- instead bind the original invocation and native proof in the same transaction.
-- This also checks changes made by generic state/checkpoint RPCs.
CREATE FUNCTION public.guard_mcp_operation() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE op jsonb; prior jsonb; ledger public.tool_invocations%ROWTYPE;
    r public.agent_task_native_writes%ROWTYPE; expected text;
BEGIN
    IF NEW.state->'operations' IS NOT DISTINCT FROM OLD.state->'operations' THEN RETURN NEW; END IF;
    IF EXISTS(SELECT 1 FROM jsonb_array_elements(OLD.state->'operations') v
              WHERE starts_with(v->>'capability','mcp.write.d')
                AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(NEW.state->'operations') n
                                WHERE n->>'id'=v->>'id' AND n->>'capability'=v->>'capability'))
    THEN RAISE insufficient_privilege; END IF;
    FOR op IN SELECT value FROM jsonb_array_elements(NEW.state->'operations')
                WHERE starts_with(value->>'capability','mcp.write.d') LOOP
        SELECT value INTO prior FROM jsonb_array_elements(OLD.state->'operations')
         WHERE value->>'id'=op->>'id';
        IF op IS NOT DISTINCT FROM prior THEN CONTINUE; END IF;
        IF prior IS NULL AND op->>'status'='reserved' THEN CONTINUE; END IF;
        IF prior IS NULL OR prior-ARRAY['status','receipt_ref'] IS DISTINCT FROM op-ARRAY['status','receipt_ref']
           OR (prior->>'status' IN ('reserved','accepted','uncertain')) IS NOT TRUE
        THEN RAISE insufficient_privilege; END IF;
        SELECT * INTO STRICT ledger FROM public.tool_invocations
         WHERE task_id=(op->>'owner_task_id')::uuid AND turn_id=(op->>'owner_turn_id')::uuid
           AND conversation_id=NEW.conversation_id AND tool_call_id=op->>'invocation_id'
           AND tool_name=op->>'tool_name' AND args_hash=op->>'arguments_sha256' AND result IS NOT NULL
           AND status=CASE WHEN op->>'status'='uncertain' THEN 'uncertain' ELSE 'succeeded' END;
        SELECT * INTO r FROM public.agent_task_native_writes
         WHERE operation_id=op->>'id' AND domain='mcp';
        IF r.operation_id IS NOT NULL AND (r.native_invocation_id IS DISTINCT FROM ledger.id
           OR r.owner_task_id<>ledger.task_id OR r.args_hash<>ledger.args_hash
           OR r.actor_user_id<>NEW.actor_user_id OR r.org_id IS DISTINCT FROM NEW.org_id
           OR op->>'capability' IS DISTINCT FROM 'mcp.write.d'||(r.intent#>>'{binding,digest}'))
        THEN RAISE insufficient_privilege; END IF;
        expected:=CASE r.response->>'state' WHEN 'completed' THEN 'completed'
             WHEN 'accepted' THEN 'accepted' WHEN 'failed' THEN 'failed_after_dispatch' ELSE 'uncertain' END;
        IF op->>'status'='failed_before_dispatch' AND r.operation_id IS NULL
           AND prior->>'status'='reserved' THEN expected:='failed_before_dispatch'; END IF;
        IF op->>'status' IS DISTINCT FROM expected OR op->>'receipt_ref' IS DISTINCT FROM
            (CASE WHEN expected IN ('accepted','completed') THEN 'mcp:'||(op->>'id') END)
        THEN RAISE insufficient_privilege; END IF;
    END LOOP;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.guard_mcp_operation() FROM PUBLIC;
CREATE TRIGGER mcp_operation_guard AFTER INSERT OR UPDATE OF state ON public.agent_task_states
FOR EACH ROW EXECUTE FUNCTION public.guard_mcp_operation();

CREATE FUNCTION public.reconcile_agent_mcp_operation(
    p_task_id uuid,p_execution_token uuid,p_logical_task_id uuid,p_expected_revision bigint,
    p_operation_id text,p_status text,p_receipt_ref text,p_result jsonb,p_error_message text DEFAULT ''
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog AS $$
DECLARE checked jsonb; s public.agent_task_states%ROWTYPE; op jsonb; next_op jsonb;
    next_state jsonb; ledger public.tool_invocations%ROWTYPE; cp jsonb; saved jsonb;
BEGIN
    checked:=public._mcp_lock_operation(p_task_id,p_execution_token,p_operation_id);
    op:=checked->'operation';
    SELECT * INTO STRICT s FROM public.agent_task_states WHERE root_task_id=p_logical_task_id
       AND owner_task_id=p_task_id AND root_task_id=(checked->>'root')::uuid FOR UPDATE;
    IF s.revision IS DISTINCT FROM p_expected_revision THEN RETURN jsonb_build_object('outcome','stale'); END IF;
    SELECT * INTO STRICT ledger FROM public.tool_invocations WHERE id=(checked->>'native_id')::uuid FOR UPDATE;
    IF (p_result#>'{tool_result,audit}' @> jsonb_build_object(
         'task_id',ledger.task_id,'tool_name',ledger.tool_name,'tool_call_id',ledger.tool_call_id,
         'args_hash',ledger.args_hash,'actor_user_id',s.actor_user_id,'org_id',s.org_id,
         'workspace_owner_id',s.actor_user_id,'conversation_id',s.conversation_id)) IS NOT TRUE
       OR p_error_message IS DISTINCT FROM '' OR p_status IS NULL
       OR p_status NOT IN ('accepted','completed','uncertain','failed_after_dispatch','failed_before_dispatch')
    THEN RAISE insufficient_privilege; END IF;
    next_op:=op||jsonb_build_object('status',p_status,'receipt_ref',p_receipt_ref);
    IF next_op=op THEN
        RETURN jsonb_build_object('outcome','reconciled','state',s.state,'operation',op);
    END IF;
    -- Serialise against a late original response. Keep an unknown response
    -- unknown, and allow the original ledger to advance only on positive proof.
    PERFORM 1 FROM public.agent_task_native_writes WHERE operation_id=p_operation_id FOR UPDATE;
    UPDATE public.tool_invocations SET status=CASE WHEN p_status='uncertain' THEN 'uncertain' ELSE 'succeeded' END,
        result=p_result,error_message='',completed_at=clock_timestamp(),updated_at=clock_timestamp()
     WHERE id=ledger.id;
    next_state:=jsonb_set(jsonb_set(s.state,'{operations}',
        (SELECT jsonb_agg(CASE WHEN value->>'id'=p_operation_id THEN next_op ELSE value END)
           FROM jsonb_array_elements(s.state->'operations'))),'{revision}',to_jsonb(s.revision+1));
    SELECT state INTO STRICT cp FROM public.conversation_turn_checkpoints WHERE task_id=p_task_id FOR UPDATE;
    IF cp->'_task_execution' IS DISTINCT FROM s.state THEN RAISE insufficient_privilege; END IF;
    saved:=public.save_agent_task_checkpoint(p_task_id,p_execution_token,'after_tool',
        jsonb_set(cp,'{_task_execution}',next_state),s.revision);
    IF saved->>'outcome' IS DISTINCT FROM 'saved' THEN RAISE insufficient_privilege; END IF;
    RETURN jsonb_build_object('outcome','reconciled','state',next_state,'operation',next_op);
END $$;
REVOKE ALL ON FUNCTION public.reconcile_agent_mcp_operation(uuid,uuid,uuid,bigint,text,text,text,jsonb,text)
FROM PUBLIC,everydayai_runtime,everydayai_worker,everydayai_sync,everydayai_wecom_runtime;
RESET ROLE;
