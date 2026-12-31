-- Refuse downgrades that could turn a protected request into an ordinary turn.
RESET ROLE;
SET LOCAL ROLE everydayai;
SET LOCAL lock_timeout='3s';
LOCK TABLE public.tasks,public.message_generation_requests IN ACCESS EXCLUSIVE MODE;
DO $guard$
BEGIN
 IF to_regclass('public.single_file_turn_grants') IS NOT NULL THEN
   IF EXISTS(SELECT FROM public.single_file_turn_grants)
      OR EXISTS(SELECT FROM public.tasks WHERE workspace_mode<>'ordinary')
      OR EXISTS(SELECT FROM public.message_generation_requests WHERE single_file_ref IS NOT NULL)
      THEN RAISE EXCEPTION 'SINGLE_FILE_COMPATIBLE_RUNTIME_REQUIRED'; END IF;
 END IF;
END $guard$;
RESET ROLE;

DO $claim$
DECLARE fn constant regprocedure := 'public.claim_next_serial_generation_turn(uuid,integer,integer)'::regprocedure;
 owner_name text; prior text; acl aclitem[];
BEGIN
 SELECT pg_get_userbyid(proowner),encode(sha256(convert_to(prosrc,'UTF8')),'hex'),proacl
 INTO STRICT owner_name,prior,acl FROM pg_proc WHERE oid=fn AND NOT prosecdef;
 IF owner_name NOT IN ('everydayai','everydayai_owner') OR has_function_privilege('public',fn,'EXECUTE')
 THEN RAISE EXCEPTION 'SINGLE_FILE_CLAIM_OWNER_DRIFT'; END IF;
 IF prior='03c91c26692dab276776b2a4c0db1b48df84c7889f2e86cdc5b0f3beeb71d53e' THEN RETURN; END IF;
 IF prior<>'baaf62589c959dc4a3e892004466a4f067a530e0131a470965c5c9b179370f88' THEN RAISE EXCEPTION 'SINGLE_FILE_CLAIM_DRIFT'; END IF;
 PERFORM set_config('role',owner_name,true);
 EXECUTE replace(pg_get_functiondef(fn),$old$    IF current_setting('app.single_file_claim',true) IS DISTINCT FROM p_conversation_id::text
       AND EXISTS(SELECT FROM public.tasks WHERE conversation_id=p_conversation_id AND workspace_mode='single_file_v1') THEN
        RETURN jsonb_build_object('outcome','single_file_v1');
    END IF;
    IF v_conversation.active_serial_task_id IS NOT NULL THEN$old$,$new$    IF v_conversation.active_serial_task_id IS NOT NULL THEN$new$);
 IF NOT EXISTS(SELECT FROM pg_proc WHERE oid=fn AND proacl IS NOT DISTINCT FROM acl AND
     encode(sha256(convert_to(prosrc,'UTF8')),'hex')='03c91c26692dab276776b2a4c0db1b48df84c7889f2e86cdc5b0f3beeb71d53e') THEN
     RAISE EXCEPTION 'SINGLE_FILE_CLAIM_CHANGE_FAILED';
 END IF;
END $claim$;
RESET ROLE;

SET LOCAL ROLE everydayai;
DROP TRIGGER IF EXISTS single_file_task_guard ON public.tasks;
DROP TRIGGER IF EXISTS single_file_message_guard ON public.messages;
DROP TRIGGER IF EXISTS single_file_request_guard ON public.message_generation_requests;
DROP TRIGGER IF EXISTS single_file_account_change ON public.users;
DROP TRIGGER IF EXISTS single_file_org_change ON public.organizations;
DROP TRIGGER IF EXISTS single_file_member_change ON public.org_members;
DROP TRIGGER IF EXISTS single_file_assignment_change ON public.org_member_assignments;
DROP TABLE IF EXISTS public.single_file_turn_grants;
DROP FUNCTION IF EXISTS public.guard_single_file_turn_v1(),public.guard_single_file_grant_v1(),
 public.invalidate_single_file_grants_v1(),public.single_file_identity_v1(uuid,uuid),
 public.single_file_request_key_v1(uuid,uuid,text), public.single_file_authority_v1(uuid,uuid,bigint),
 public.claim_single_file_request_v1(uuid,uuid,uuid,varchar,char,varchar,uuid,text),
 public.enqueue_single_file_turn_v1(jsonb,uuid,uuid,text,jsonb,uuid,jsonb),
 public.claim_next_single_file_turn_v1(uuid,integer,integer),public.read_single_file_grant_v1(uuid,uuid,uuid),
 public.read_running_single_file_grant_v1(uuid,uuid,uuid,uuid),
 public.revoke_single_file_grant_v1(uuid,uuid,uuid),public.read_single_file_result_v1(uuid,uuid,uuid),
 public.store_single_file_result_v1(uuid,uuid,uuid,uuid,text),public.claim_single_file_operation_v1(uuid,uuid,uuid,uuid,text);
ALTER TABLE public.tasks DROP COLUMN IF EXISTS workspace_mode;
ALTER TABLE public.message_generation_requests DROP COLUMN IF EXISTS single_file_ref;
ALTER TABLE public.tool_invocations DROP COLUMN IF EXISTS single_file_started_at;
RESET ROLE;
