-- Single-file Web turns. Install transactionally while actor consumers are stopped.
RESET ROLE;
SET LOCAL ROLE everydayai;
SET LOCAL lock_timeout='3s';
ALTER TABLE public.tasks ADD COLUMN IF NOT EXISTS workspace_mode text NOT NULL DEFAULT 'ordinary'
    CHECK (workspace_mode IN ('ordinary','single_file_v1'));
ALTER TABLE public.message_generation_requests ADD COLUMN IF NOT EXISTS single_file_ref text;
CREATE TABLE IF NOT EXISTS public.single_file_turn_grants (
    task_id uuid PRIMARY KEY, request_id uuid NOT NULL UNIQUE, user_id uuid NOT NULL, org_id uuid,
    conversation_id uuid NOT NULL UNIQUE, turn_id uuid NOT NULL, input_message_id uuid NOT NULL,
    assistant_message_id uuid NOT NULL, external_task_id text NOT NULL,
    request_key_hash text NOT NULL UNIQUE, request_fingerprint text NOT NULL,
    input_revision bigint NOT NULL CHECK(input_revision>=0),
    workspace_owner_id uuid NOT NULL CHECK(workspace_owner_id=user_id),
    resource_id text NOT NULL CHECK(left(resource_id,6)='fref1_' AND length(resource_id) BETWEEN 8 AND 16384),
    resource_version text NOT NULL CHECK(resource_version ~ '^[a-f0-9]{64}$'),
    authority_version bigint NOT NULL CHECK(authority_version>0), grant_version bigint NOT NULL DEFAULT 1,
    expires_at timestamptz NOT NULL CHECK(isfinite(expires_at)), revoked_at timestamptz,
    result_text text, result_token uuid, issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK((revoked_at IS NULL AND grant_version=1) OR
          (revoked_at IS NOT NULL AND grant_version=2 AND result_text IS NULL AND result_token IS NULL))
);
CREATE INDEX IF NOT EXISTS single_file_principal ON public.single_file_turn_grants(user_id,org_id) WHERE revoked_at IS NULL;
REVOKE ALL ON public.single_file_turn_grants FROM PUBLIC;
ALTER TABLE public.tool_invocations ADD COLUMN IF NOT EXISTS single_file_started_at timestamptz;

CREATE OR REPLACE FUNCTION public.single_file_request_key_v1(uuid,uuid,text) RETURNS text
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT encode(sha256(convert_to(jsonb_build_array($1,$2,$3)::text,'UTF8')),'hex')
$$;

-- The request cache may expire. The admitted key stays bound to the original task.
CREATE OR REPLACE FUNCTION public.claim_single_file_request_v1(
    p_org_id uuid,p_user_id uuid,p_conversation_id uuid,p_idempotency_key varchar,
    p_request_fingerprint char(64),p_client_task_id varchar,p_assistant_message_id uuid,p_resource_id text)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE c conversations%ROWTYPE; g single_file_turn_grants%ROWTYPE; r jsonb;
BEGIN
 SELECT * INTO c FROM conversations WHERE id=p_conversation_id FOR UPDATE;
 IF NOT FOUND OR NOT single_file_identity_v1(p_user_id,p_org_id) OR c.user_id IS DISTINCT FROM p_user_id OR c.org_id IS DISTINCT FROM p_org_id
    OR c.source IS DISTINCT FROM 'web' OR c.scope_type IS DISTINCT FROM 'user'
    OR p_resource_id IS NULL OR left(p_resource_id,6)<>'fref1_' THEN RAISE EXCEPTION 'SINGLE_FILE_SCOPE_INVALID'; END IF;
 SELECT * INTO g FROM single_file_turn_grants
 WHERE request_key_hash=single_file_request_key_v1(p_user_id,p_org_id,p_idempotency_key);
 IF FOUND THEN
   IF g.conversation_id IS DISTINCT FROM c.id OR g.request_fingerprint IS DISTINCT FROM p_request_fingerprint
      OR g.resource_id IS DISTINCT FROM p_resource_id OR g.external_task_id IS DISTINCT FROM p_client_task_id
      OR g.assistant_message_id IS DISTINCT FROM p_assistant_message_id THEN
     RETURN jsonb_build_object('outcome','fingerprint_mismatch','request_id',g.request_id);
   END IF;
   RETURN jsonb_build_object('outcome','admitted','request_id',g.request_id,'task_id',g.external_task_id,
     'assistant_message_id',g.assistant_message_id,'created_at',g.issued_at,
     'status',coalesce((SELECT status::text FROM tasks WHERE id=g.task_id AND workspace_mode='single_file_v1'),'failed'));
 END IF;
 IF EXISTS(SELECT FROM single_file_turn_grants WHERE conversation_id=c.id) THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED'; END IF;
 r:=claim_message_generation_request(p_org_id,p_user_id,p_conversation_id,p_idempotency_key,
                                      p_request_fingerprint,p_client_task_id,p_assistant_message_id);
 IF r->>'outcome'='claimed' THEN
   IF c.context_revision<>0 OR c.active_serial_task_id IS NOT NULL OR c.last_closed_message_id IS NOT NULL
      OR EXISTS(SELECT FROM messages WHERE conversation_id=c.id)
      OR EXISTS(SELECT FROM tasks WHERE conversation_id=c.id)
      OR EXISTS(SELECT FROM message_generation_requests WHERE conversation_id=c.id AND id<>(r->>'request_id')::uuid)
      THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_NOT_EMPTY'; END IF;
   UPDATE message_generation_requests SET single_file_ref=p_resource_id WHERE id=(r->>'request_id')::uuid;
 END IF;
 RETURN r-'stored_response_body';
END $$;

CREATE OR REPLACE FUNCTION public.single_file_authority_v1(p_user_id uuid,p_org_id uuid,p_version bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 PERFORM 1 FROM users WHERE id=p_user_id AND status='active' FOR SHARE;
 IF NOT FOUND THEN RETURN false; END IF;
 IF p_org_id IS NULL THEN RETURN p_version=1; END IF;
 PERFORM 1 FROM organizations WHERE id=p_org_id AND status='active' FOR SHARE;
 IF NOT FOUND THEN RETURN false; END IF;
 PERFORM 1 FROM org_members WHERE org_id=p_org_id AND user_id=p_user_id AND status='active' FOR SHARE;
 IF NOT FOUND THEN RETURN false; END IF;
 PERFORM 1 FROM org_member_assignments WHERE org_id=p_org_id AND user_id=p_user_id
     AND is_primary AND perm_version=p_version FOR SHARE;
 RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.enqueue_single_file_turn_v1(
 p_task_data jsonb,p_input_message_id uuid,p_turn_id uuid,p_execution_mode text,
 p_delivery_context jsonb,p_org_id uuid,p_grant jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE c conversations%ROWTYPE; req message_generation_requests%ROWTYPE; g single_file_turn_grants%ROWTYPE;
 t uuid:=(p_task_data->>'id')::uuid; u uuid:=(p_task_data->>'user_id')::uuid;
 o uuid:=(p_task_data->>'assistant_message_id')::uuid; rid uuid:=(p_grant->>'request_id')::uuid;
 v bigint:=(p_grant->>'authority_version')::bigint; deadline timestamptz:=(p_grant->>'expires_at')::timestamptz;
 result jsonb;
BEGIN
 SELECT * INTO c FROM conversations WHERE id=(p_task_data->>'conversation_id')::uuid FOR UPDATE;
 IF NOT FOUND OR NOT single_file_identity_v1(u,p_org_id) OR c.user_id IS DISTINCT FROM u OR c.org_id IS DISTINCT FROM p_org_id
    OR (p_task_data->>'org_id')::uuid IS DISTINCT FROM p_org_id
    OR c.source IS DISTINCT FROM 'web' OR c.scope_type IS DISTINCT FROM 'user'
    OR p_execution_mode IS DISTINCT FROM 'serial' OR (p_grant->>'workspace_owner_id')::uuid IS DISTINCT FROM u
    OR (p_delivery_context @> '{"actor":true,"channel":"web","workspace_mode":"single_file_v1"}') IS NOT TRUE
    OR p_task_data#>>'{request_params,workspace_mode}' IS DISTINCT FROM 'single_file_v1'
    OR p_grant - ARRAY['request_id','workspace_owner_id','input_revision','resource_id','resource_version','authority_version','expires_at'] <> '{}'
    THEN RAISE EXCEPTION 'SINGLE_FILE_SCOPE_INVALID'; END IF;
 SELECT * INTO g FROM single_file_turn_grants WHERE conversation_id=c.id;
 IF FOUND THEN
   IF (g.task_id,g.request_id,g.input_message_id,g.assistant_message_id,g.turn_id,g.resource_id,g.resource_version,
       g.input_revision,g.authority_version,g.external_task_id) IS DISTINCT FROM
      (t,rid,p_input_message_id,o,p_turn_id,p_grant->>'resource_id',p_grant->>'resource_version',
       (p_grant->>'input_revision')::bigint,v,p_task_data->>'external_task_id')
      THEN RAISE EXCEPTION 'SINGLE_FILE_REPLAY_CONFLICT'; END IF;
   RETURN jsonb_build_object('task_id',t,'already_enqueued',true);
 END IF;
 SELECT * INTO req FROM message_generation_requests WHERE id=rid AND conversation_id=c.id
     AND user_id=u AND org_id IS NOT DISTINCT FROM p_org_id AND status='processing'
     AND client_task_id=p_task_data->>'client_task_id' AND client_task_id=p_task_data->>'external_task_id'
     AND assistant_message_id=o AND single_file_ref=p_grant->>'resource_id' FOR UPDATE;
 IF NOT FOUND OR c.context_revision IS DISTINCT FROM (p_grant->>'input_revision')::bigint
    OR c.context_revision<>0 OR c.last_closed_message_id IS NOT NULL OR c.active_serial_task_id IS NOT NULL
    OR EXISTS(SELECT FROM message_generation_requests WHERE conversation_id=c.id AND id<>rid)
    OR EXISTS(SELECT FROM messages WHERE conversation_id=c.id AND id NOT IN(p_input_message_id,o))
    OR EXISTS(SELECT FROM tasks WHERE conversation_id=c.id OR id=t)
    THEN RAISE EXCEPTION 'SINGLE_FILE_ADMISSION_CONFLICT'; END IF;
 PERFORM 1 FROM messages WHERE id=p_input_message_id AND conversation_id=c.id FOR UPDATE;
 PERFORM 1 FROM messages WHERE id=o AND conversation_id=c.id FOR UPDATE;
 IF single_file_authority_v1(u,p_org_id,v) IS NOT TRUE OR deadline IS NULL OR NOT isfinite(deadline)
    OR least(deadline,req.expires_at)<=clock_timestamp() THEN RAISE EXCEPTION 'SINGLE_FILE_AUTHORITY_UNAVAILABLE'; END IF;
 PERFORM set_config('app.single_file_enqueue',t::text,true);
 INSERT INTO single_file_turn_grants(task_id,request_id,user_id,org_id,conversation_id,turn_id,
    input_message_id,assistant_message_id,external_task_id,request_key_hash,request_fingerprint,input_revision,
    workspace_owner_id,resource_id,resource_version,authority_version,expires_at)
 VALUES(t,rid,u,p_org_id,c.id,p_turn_id,p_input_message_id,o,req.client_task_id,
    single_file_request_key_v1(u,p_org_id,req.idempotency_key),req.request_fingerprint,c.context_revision,
    u,req.single_file_ref,p_grant->>'resource_version',v,least(deadline,req.expires_at));
 result:=enqueue_generation_turn(p_task_data,p_input_message_id,p_turn_id,p_execution_mode,p_delivery_context,p_org_id);
 IF (result->>'already_enqueued')::boolean IS DISTINCT FROM false OR least(deadline,req.expires_at)<=clock_timestamp()
    THEN RAISE EXCEPTION 'SINGLE_FILE_ADMISSION_CONFLICT'; END IF;
 PERFORM set_config('app.single_file_enqueue','',true);
 RETURN result;
END $$;

CREATE OR REPLACE FUNCTION public.single_file_identity_v1(u uuid,o uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT u IS NOT NULL AND u IS NOT DISTINCT FROM nullif(current_setting('app.actor_user_id',true),'')::uuid
 AND o IS NOT DISTINCT FROM nullif(current_setting('app.org_id',true),'')::uuid
$$;

CREATE OR REPLACE FUNCTION public.guard_single_file_turn_v1()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE g single_file_turn_grants%ROWTYPE;
BEGIN
 IF TG_OP='INSERT' AND NEW.conversation_id IS NOT NULL THEN
    PERFORM 1 FROM conversations WHERE id=NEW.conversation_id FOR KEY SHARE;
 END IF;
 IF TG_TABLE_NAME='message_generation_requests' THEN
    IF EXISTS(SELECT FROM message_generation_requests WHERE conversation_id=NEW.conversation_id
              AND single_file_ref IS NOT NULL AND idempotency_key<>NEW.idempotency_key)
       OR EXISTS(SELECT FROM single_file_turn_grants WHERE conversation_id=NEW.conversation_id OR
       request_key_hash=single_file_request_key_v1(NEW.user_id,NEW.org_id,NEW.idempotency_key))
    THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED'; END IF;
    RETURN NEW;
 END IF;
 IF TG_OP='UPDATE' AND NEW.conversation_id IS DISTINCT FROM OLD.conversation_id THEN
   IF EXISTS(SELECT FROM single_file_turn_grants WHERE conversation_id IN(NEW.conversation_id,OLD.conversation_id))
   THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED'; END IF;
 END IF;
 SELECT task_id,user_id,org_id,turn_id,input_message_id,assistant_message_id
 INTO g.task_id,g.user_id,g.org_id,g.turn_id,g.input_message_id,g.assistant_message_id
 FROM single_file_turn_grants WHERE conversation_id=NEW.conversation_id;
 IF TG_TABLE_NAME='messages' THEN
    IF g.task_id IS NULL THEN RETURN NEW; END IF;
    IF TG_OP='INSERT' OR NEW.id NOT IN(g.input_message_id,g.assistant_message_id)
       OR NEW.id IS DISTINCT FROM OLD.id OR NEW.role IS DISTINCT FROM OLD.role
       OR NEW.turn_id IS DISTINCT FROM g.turn_id OR NEW.org_id IS DISTINCT FROM g.org_id
       OR (NEW.id=g.input_message_id AND NEW.content IS DISTINCT FROM OLD.content)
       THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED'; END IF;
    IF NEW.id=g.assistant_message_id AND NEW.content IS DISTINCT FROM OLD.content AND
       coalesce(NEW.content::jsonb,'[]') NOT IN ('[]'::jsonb,
         '[{"type":"text","text":"单文件分析已结束，请在授权范围内查看结果。"}]'::jsonb)
       THEN RAISE EXCEPTION 'SINGLE_FILE_RESULT_PRIVATE'; END IF;
    RETURN NEW;
 END IF;
 IF TG_OP='UPDATE' AND OLD.workspace_mode IS DISTINCT FROM NEW.workspace_mode THEN
    RAISE EXCEPTION 'SINGLE_FILE_MODE_IMMUTABLE';
 END IF;
 IF g.task_id IS NULL THEN
    IF TG_OP='INSERT' AND EXISTS(SELECT FROM message_generation_requests
          WHERE conversation_id=NEW.conversation_id AND single_file_ref IS NOT NULL)
       OR NEW.workspace_mode<>'ordinary' OR NEW.delivery_context->>'workspace_mode'='single_file_v1'
       OR NEW.request_params->>'workspace_mode'='single_file_v1' THEN RAISE EXCEPTION 'SINGLE_FILE_BINDING_MISSING'; END IF;
    RETURN NEW;
 END IF;
 IF TG_OP='INSERT' THEN
    NEW.workspace_mode:='single_file_v1';
 ELSIF (NEW.model_id,NEW.external_task_id,NEW.client_task_id,NEW.delivery_context,NEW.request_params-'_image_sources_v1')
     IS DISTINCT FROM (OLD.model_id,OLD.external_task_id,OLD.client_task_id,OLD.delivery_context,OLD.request_params-'_image_sources_v1')
    THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED';
 END IF;
 IF (NEW.id,NEW.user_id,NEW.org_id,NEW.input_message_id,NEW.assistant_message_id,NEW.turn_id)
    IS DISTINCT FROM (g.task_id,g.user_id,g.org_id,g.input_message_id,g.assistant_message_id,g.turn_id)
    OR NEW.workspace_mode<>'single_file_v1' OR NEW.execution_mode<>'serial' OR NEW.type<>'chat'
    OR NEW.request_params->>'workspace_mode' IS DISTINCT FROM 'single_file_v1'
    OR (NEW.delivery_context @> '{"actor":true,"workspace_mode":"single_file_v1"}') IS NOT TRUE
    OR TG_OP='INSERT' AND current_setting('app.single_file_enqueue',true) IS DISTINCT FROM NEW.id::text
    THEN RAISE EXCEPTION 'SINGLE_FILE_TURN_CLOSED'; END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS single_file_task_guard ON public.tasks;
CREATE TRIGGER single_file_task_guard BEFORE INSERT OR UPDATE OF workspace_mode,conversation_id,delivery_context,request_params,
  execution_mode,turn_id,input_message_id,assistant_message_id,user_id,org_id,type,id,model_id,external_task_id,client_task_id ON public.tasks
  FOR EACH ROW EXECUTE FUNCTION public.guard_single_file_turn_v1();
DROP TRIGGER IF EXISTS single_file_message_guard ON public.messages;
CREATE TRIGGER single_file_message_guard BEFORE INSERT OR UPDATE OF content,turn_id,conversation_id,id,role,org_id
  ON public.messages FOR EACH ROW EXECUTE FUNCTION public.guard_single_file_turn_v1();
DROP TRIGGER IF EXISTS single_file_request_guard ON public.message_generation_requests;
CREATE TRIGGER single_file_request_guard BEFORE INSERT ON public.message_generation_requests
  FOR EACH ROW EXECUTE FUNCTION public.guard_single_file_turn_v1();

CREATE OR REPLACE FUNCTION public.guard_single_file_grant_v1()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   IF current_setting('app.single_file_enqueue',true) IS DISTINCT FROM NEW.task_id::text
      OR NOT single_file_identity_v1(NEW.user_id,NEW.org_id)
      THEN RAISE EXCEPTION 'SINGLE_FILE_ISSUER_REQUIRED'; END IF;
 ELSIF TG_OP='DELETE' OR OLD.revoked_at IS NOT NULL
   OR (to_jsonb(NEW)-ARRAY['revoked_at','grant_version','result_text','result_token'])
     IS DISTINCT FROM (to_jsonb(OLD)-ARRAY['revoked_at','grant_version','result_text','result_token'])
   OR (NEW.revoked_at IS NULL AND OLD.result_text IS NOT NULL)
   THEN RAISE EXCEPTION 'SINGLE_FILE_GRANT_IMMUTABLE';
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS single_file_grant_guard ON public.single_file_turn_grants;
CREATE TRIGGER single_file_grant_guard BEFORE INSERT OR UPDATE OR DELETE ON public.single_file_turn_grants
 FOR EACH ROW EXECUTE FUNCTION public.guard_single_file_grant_v1();

CREATE OR REPLACE FUNCTION public.read_single_file_grant_v1(p_task_id uuid,p_user_id uuid,p_org_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE g single_file_turn_grants%ROWTYPE;
BEGIN
 IF NOT single_file_identity_v1(p_user_id,p_org_id) THEN RETURN '{"outcome":"unavailable"}'; END IF;
 SELECT a.* INTO g FROM single_file_turn_grants a JOIN tasks t ON t.id=a.task_id
   WHERE a.task_id=p_task_id AND a.user_id=p_user_id AND a.org_id IS NOT DISTINCT FROM p_org_id
   AND t.workspace_mode='single_file_v1' AND t.delivery_context->>'workspace_mode'=t.workspace_mode
   AND t.request_params->>'workspace_mode'=t.workspace_mode AND t.status IN ('pending','running','completed')
   AND (a.user_id,a.org_id,a.turn_id,a.conversation_id,a.input_message_id,a.assistant_message_id)
      IS NOT DISTINCT FROM (t.user_id,t.org_id,t.turn_id,t.conversation_id,t.input_message_id,t.assistant_message_id);
 IF NOT FOUND OR g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp()
    OR single_file_authority_v1(p_user_id,p_org_id,g.authority_version) IS NOT TRUE
    THEN RETURN '{"outcome":"unavailable"}'; END IF;
 SELECT * INTO g FROM single_file_turn_grants WHERE task_id=p_task_id FOR SHARE;
 IF NOT FOUND OR g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp() THEN RETURN '{"outcome":"unavailable"}'; END IF;
 RETURN (to_jsonb(g)-ARRAY['result_text','result_token','request_key_hash','request_fingerprint'])
     || jsonb_build_object('outcome','active','workspace_mode','single_file_v1','actions',jsonb_build_array('read','analysis'));
END $$;

CREATE OR REPLACE FUNCTION public.read_running_single_file_grant_v1(
 p_task_id uuid,p_user_id uuid,p_org_id uuid,p_execution_token uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE lease timestamptz; receipt jsonb;
BEGIN
 IF NOT single_file_identity_v1(p_user_id,p_org_id) THEN RETURN '{"outcome":"unavailable"}'; END IF;
 SELECT lease_expires_at INTO lease FROM tasks WHERE id=p_task_id AND user_id=p_user_id
   AND org_id IS NOT DISTINCT FROM p_org_id AND status='running' AND workspace_mode='single_file_v1'
   AND execution_token=p_execution_token FOR SHARE;
 IF NOT FOUND OR lease IS NULL OR lease<=clock_timestamp() THEN RETURN '{"outcome":"unavailable"}'; END IF;
 receipt:=read_single_file_grant_v1(p_task_id,p_user_id,p_org_id);
 IF lease<=clock_timestamp() THEN RETURN '{"outcome":"unavailable"}'; END IF;
 RETURN receipt;
END $$;

CREATE OR REPLACE FUNCTION public.revoke_single_file_grant_v1(p_task_id uuid,p_user_id uuid,p_org_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 IF NOT single_file_identity_v1(p_user_id,p_org_id) THEN RETURN '{"outcome":"unavailable"}'; END IF;
 PERFORM 1 FROM tasks WHERE id=p_task_id AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id
    AND workspace_mode='single_file_v1' FOR UPDATE;
 UPDATE single_file_turn_grants SET grant_version=2,revoked_at=clock_timestamp(),result_text=NULL,result_token=NULL
 WHERE task_id=p_task_id AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id AND revoked_at IS NULL;
 IF NOT FOUND AND NOT EXISTS(SELECT FROM single_file_turn_grants WHERE task_id=p_task_id
   AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id) THEN RETURN '{"outcome":"unavailable"}'; END IF;
 WITH stopped AS (
   UPDATE tasks SET status='failed',terminal_reason='single_file_unavailable',completed_at=clock_timestamp()
     WHERE id=p_task_id AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id
       AND workspace_mode='single_file_v1' AND status='pending' AND execution_attempt=0
     RETURNING assistant_message_id,conversation_id
 )
 UPDATE messages m SET status='failed',is_error=true FROM stopped s
   WHERE m.id=s.assistant_message_id AND m.conversation_id=s.conversation_id;
 RETURN '{"outcome":"revoked"}';
END $$;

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

CREATE OR REPLACE FUNCTION public.store_single_file_result_v1(
 p_task_id uuid,p_user_id uuid,p_org_id uuid,p_execution_token uuid,p_text text)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE t tasks%ROWTYPE;
BEGIN
 SELECT * INTO t FROM tasks WHERE id=p_task_id AND status='running' AND execution_token=p_execution_token
    AND user_id=p_user_id AND org_id IS NOT DISTINCT FROM p_org_id FOR UPDATE;
 IF NOT FOUND OR p_text IS NULL OR octet_length(p_text) NOT BETWEEN 1 AND 1048576
    OR read_single_file_grant_v1(p_task_id,p_user_id,p_org_id)->>'outcome'<>'active'
    OR t.lease_expires_at IS NULL OR t.lease_expires_at<=clock_timestamp()
    THEN RETURN '{"outcome":"unavailable"}'; END IF;
 UPDATE single_file_turn_grants SET result_text=p_text,result_token=p_execution_token
   WHERE task_id=t.id AND revoked_at IS NULL AND expires_at>clock_timestamp() AND result_text IS NULL;
 IF NOT FOUND AND NOT EXISTS(SELECT FROM single_file_turn_grants WHERE task_id=t.id
      AND result_token=p_execution_token AND result_text=p_text AND expires_at>clock_timestamp())
    THEN RETURN '{"outcome":"unavailable"}'; END IF;
 RETURN '{"outcome":"stored"}';
END $$;

CREATE OR REPLACE FUNCTION public.read_single_file_result_v1(p_task_id uuid,p_user_id uuid,p_org_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE body text;
BEGIN
 IF read_single_file_grant_v1(p_task_id,p_user_id,p_org_id)->>'outcome'='active' THEN
   SELECT g.result_text INTO body FROM single_file_turn_grants g JOIN tasks t ON t.id=g.task_id
   WHERE t.id=p_task_id AND t.status='completed' AND t.execution_token=g.result_token
      AND g.revoked_at IS NULL AND g.expires_at>clock_timestamp();
 END IF;
 IF body IS NULL THEN RETURN '{"outcome":"unavailable"}'; END IF;
 RETURN jsonb_build_object('outcome','available','result_text',body);
END $$;

-- Preserve the 277 claim implementation and all lease/terminal accounting.
CREATE OR REPLACE FUNCTION public.claim_next_single_file_turn_v1(
 p_conversation_id uuid,p_lease_seconds integer DEFAULT 90,p_max_attempts integer DEFAULT 3)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE t tasks%ROWTYPE; result jsonb;
BEGIN
 PERFORM 1 FROM conversations WHERE id=p_conversation_id FOR UPDATE;
 SELECT * INTO t FROM tasks WHERE conversation_id=p_conversation_id AND workspace_mode='single_file_v1' FOR UPDATE;
 IF NOT FOUND THEN RETURN '{"outcome":"empty"}'; END IF;
 IF t.status NOT IN('pending','running') THEN RETURN '{"outcome":"empty"}'; END IF;
 IF t.status='running' AND t.lease_expires_at>clock_timestamp() THEN RETURN '{"outcome":"busy"}'; END IF;
 -- Never run a second model turn after an uncertain first attempt.
 IF t.status='running' OR t.execution_attempt>0
    OR t.request_params->>'workspace_mode' IS DISTINCT FROM t.workspace_mode
    OR t.delivery_context->>'workspace_mode' IS DISTINCT FROM t.workspace_mode
    OR single_file_authority_v1(t.user_id,t.org_id,
        (SELECT authority_version FROM single_file_turn_grants WHERE task_id=t.id)) IS NOT TRUE
    OR NOT EXISTS(SELECT FROM single_file_turn_grants WHERE task_id=t.id AND conversation_id=p_conversation_id
    AND user_id=t.user_id AND org_id IS NOT DISTINCT FROM t.org_id AND revoked_at IS NULL
    AND grant_version=1 AND expires_at>clock_timestamp() FOR SHARE)
 THEN
    UPDATE tasks SET status='failed',terminal_reason='single_file_unavailable',completed_at=clock_timestamp(),
      execution_token=NULL,lease_expires_at=NULL WHERE id=t.id;
    UPDATE messages SET status='failed',is_error=true WHERE id=t.assistant_message_id AND conversation_id=t.conversation_id;
    UPDATE conversations SET active_serial_task_id=NULL,actor_updated_at=clock_timestamp()
      WHERE id=t.conversation_id AND active_serial_task_id=t.id;
    RETURN '{"outcome":"unavailable"}';
 END IF;
 PERFORM set_config('app.single_file_claim',p_conversation_id::text,true);
 result:=claim_next_serial_generation_turn(p_conversation_id,p_lease_seconds,p_max_attempts);
 PERFORM set_config('app.single_file_claim','',true);
 IF result->>'outcome'='claimed' AND ((result->>'task_id')::uuid IS DISTINCT FROM t.id OR
     NOT EXISTS(SELECT FROM single_file_turn_grants WHERE task_id=t.id AND expires_at>clock_timestamp()))
    THEN RAISE EXCEPTION 'SINGLE_FILE_CLAIM_INVALID'; END IF;
 RETURN result || '{"workspace_mode":"single_file_v1"}'::jsonb;
END $$;

CREATE OR REPLACE FUNCTION public.invalidate_single_file_grants_v1()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE previous jsonb:=to_jsonb(OLD); actor uuid; tenant uuid;
BEGIN
 IF TG_OP='UPDATE' THEN
   IF TG_TABLE_NAME IN ('users','organizations') AND previous->'status' IS NOT DISTINCT FROM to_jsonb(NEW)->'status'
      OR TG_TABLE_NAME='org_members' AND previous IS NOT DISTINCT FROM to_jsonb(NEW)
      OR TG_TABLE_NAME='org_member_assignments' AND previous IS NOT DISTINCT FROM to_jsonb(NEW)
      THEN RETURN NEW; END IF;
 END IF;
 IF TG_TABLE_NAME='users' THEN actor:=OLD.id;
 ELSIF TG_TABLE_NAME='organizations' THEN tenant:=OLD.id;
 ELSE actor:=OLD.user_id; tenant:=OLD.org_id;
 END IF;
 UPDATE single_file_turn_grants SET revoked_at=clock_timestamp(),grant_version=2,result_text=NULL,result_token=NULL
 WHERE revoked_at IS NULL AND (actor IS NULL OR user_id=actor) AND (tenant IS NULL OR org_id=tenant);
 RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS single_file_account_change ON public.users;
CREATE TRIGGER single_file_account_change AFTER UPDATE OF status OR DELETE ON public.users
 FOR EACH ROW EXECUTE FUNCTION public.invalidate_single_file_grants_v1();
DROP TRIGGER IF EXISTS single_file_org_change ON public.organizations;
CREATE TRIGGER single_file_org_change AFTER UPDATE OF status OR DELETE ON public.organizations
 FOR EACH ROW EXECUTE FUNCTION public.invalidate_single_file_grants_v1();
DROP TRIGGER IF EXISTS single_file_member_change ON public.org_members;
CREATE TRIGGER single_file_member_change AFTER UPDATE OF status,role,user_id,org_id OR DELETE ON public.org_members
 FOR EACH ROW EXECUTE FUNCTION public.invalidate_single_file_grants_v1();
DROP TRIGGER IF EXISTS single_file_assignment_change ON public.org_member_assignments;
CREATE TRIGGER single_file_assignment_change AFTER UPDATE OR DELETE ON public.org_member_assignments
 FOR EACH ROW EXECUTE FUNCTION public.invalidate_single_file_grants_v1();

DO $permissions$
DECLARE f regprocedure;
BEGIN
 FOR f IN SELECT oid::regprocedure FROM pg_proc WHERE pronamespace='public'::regnamespace
   AND proname IN ('single_file_request_key_v1','claim_single_file_request_v1','single_file_authority_v1',
      'enqueue_single_file_turn_v1','single_file_identity_v1','guard_single_file_turn_v1','guard_single_file_grant_v1',
      'read_single_file_grant_v1','read_running_single_file_grant_v1','revoke_single_file_grant_v1','claim_single_file_operation_v1',
      'store_single_file_result_v1','read_single_file_result_v1','claim_next_single_file_turn_v1','invalidate_single_file_grants_v1')
 LOOP EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC',f); END LOOP;
END $permissions$;
-- Existing queue writers need only the non-content columns used by the guard.
GRANT SELECT(task_id,user_id,org_id,conversation_id,turn_id,input_message_id,assistant_message_id,request_key_hash)
 ON public.single_file_turn_grants TO everydayai_owner,everydayai_worker;
GRANT EXECUTE ON FUNCTION public.single_file_request_key_v1(uuid,uuid,text) TO everydayai_owner,everydayai_worker;
RESET ROLE;

DO $claim$
DECLARE fn constant regprocedure := 'public.claim_next_serial_generation_turn(uuid,integer,integer)'::regprocedure;
 owner_name text; prior text; acl aclitem[];
BEGIN
 SELECT pg_get_userbyid(proowner),encode(sha256(convert_to(prosrc,'UTF8')),'hex'),proacl
 INTO STRICT owner_name,prior,acl FROM pg_proc WHERE oid=fn AND NOT prosecdef;
 IF owner_name NOT IN ('everydayai','everydayai_owner') OR has_function_privilege('public',fn,'EXECUTE')
 THEN RAISE EXCEPTION 'SINGLE_FILE_CLAIM_OWNER_DRIFT'; END IF;
 IF prior='baaf62589c959dc4a3e892004466a4f067a530e0131a470965c5c9b179370f88' THEN RETURN; END IF;
 IF prior<>'03c91c26692dab276776b2a4c0db1b48df84c7889f2e86cdc5b0f3beeb71d53e' THEN RAISE EXCEPTION 'SINGLE_FILE_CLAIM_DRIFT'; END IF;
 PERFORM set_config('role',owner_name,true);
 EXECUTE replace(pg_get_functiondef(fn),$old$    IF v_conversation.active_serial_task_id IS NOT NULL THEN$old$,$new$    IF current_setting('app.single_file_claim',true) IS DISTINCT FROM p_conversation_id::text
       AND EXISTS(SELECT FROM public.tasks WHERE conversation_id=p_conversation_id AND workspace_mode='single_file_v1') THEN
        RETURN jsonb_build_object('outcome','single_file_v1');
    END IF;
    IF v_conversation.active_serial_task_id IS NOT NULL THEN$new$);
 IF NOT EXISTS(SELECT FROM pg_proc WHERE oid=fn AND proacl IS NOT DISTINCT FROM acl AND
     encode(sha256(convert_to(prosrc,'UTF8')),'hex')='baaf62589c959dc4a3e892004466a4f067a530e0131a470965c5c9b179370f88') THEN
     RAISE EXCEPTION 'SINGLE_FILE_CLAIM_CHANGE_FAILED';
 END IF;
END $claim$;
RESET ROLE;
