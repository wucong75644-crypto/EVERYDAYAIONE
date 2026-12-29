-- Empty isolated rehearsal only. Never remove a live fence, ledger or unresolved work.
-- Refuse under partial RLS visibility. Roll back subsequent projections first.
RESET ROLE;
SET LOCAL row_security=off;
LOCK TABLE public.detail_execution_controls,public.ecom_image_plans,public.tasks IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
 IF EXISTS(SELECT 1 FROM public.detail_execution_controls)
  OR EXISTS(SELECT 1 FROM public.ecom_image_plans WHERE source_kind='detail_project'
      AND (acceptance_guard<>'{}' OR execution_guard<>'{}' OR delivery_recovery<>'{}' OR status IN ('planning','failed')
           OR lease_token IS NOT NULL OR public.detail_unresolved(recovery_state)))
  OR EXISTS(SELECT 1 FROM public.tasks WHERE request_params#>>'{_media_request_v1,origin,destination}'='detail_project'
      AND (status NOT IN ('completed','failed','cancelled')
        OR request_params#>>'{_media_lifecycle_v1,phase}' IS DISTINCT FROM 'published')) THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_ROLLBACK_UNSAFE';
 END IF;
END $$;
SET LOCAL row_security=on;
SET LOCAL ROLE everydayai;
DROP TRIGGER guard_detail_new_order ON public.tasks;
DROP FUNCTION public.guard_detail_new_order();
RESET ROLE;
SET LOCAL ROLE everydayai_owner;
CREATE OR REPLACE FUNCTION public.start_detail_page_run(p_project_id UUID,p_version INTEGER,p_request_id UUID,p_plans JSONB)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE d public.detail_projects%ROWTYPE; actor UUID:=NULLIF(current_setting('app.actor_user_id',true),'')::uuid;
 org UUID:=NULLIF(current_setting('app.org_id',true),'')::uuid; entry JSONB;
BEGIN
 IF SESSION_USER<>'everydayai' OR current_setting('app.access_kind',true)<>'runtime' OR actor IS NULL OR p_request_id IS NULL THEN
  RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 SELECT * INTO d FROM public.detail_projects WHERE id=p_project_id AND user_id=actor AND org_id IS NOT DISTINCT FROM org FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'DETAIL_PROJECT_DENIED' USING ERRCODE='42501'; END IF;
 IF d.run_state->>'request_id'=p_request_id::text THEN RETURN to_jsonb(d); END IF;
 IF d.status NOT IN ('draft','completed','failed') THEN RAISE EXCEPTION 'DETAIL_RUN_ACTIVE' USING ERRCODE='55000'; END IF;
 IF d.version<>p_version THEN RAISE EXCEPTION 'DETAIL_PROJECT_VERSION_CONFLICT' USING ERRCODE='55000'; END IF;
 -- Do not strand unresolved provider work when advancing the current run.
 IF EXISTS(SELECT 1 FROM public.ecom_image_plans p WHERE p.project_id=d.id
   AND p.generation_run_id::text=d.run_state->>'run_id' AND (p.status='planning'
    OR EXISTS(SELECT 1 FROM jsonb_each(COALESCE(p.recovery_state->'attempts','{}'::jsonb)) a
       WHERE a.value->>'outcome' IN ('started','uncertain') AND NOT public.detail_attempt_is_closed_timeout(a.value))))
  OR EXISTS(SELECT 1 FROM public.tasks t WHERE t.user_id=actor AND t.org_id IS NOT DISTINCT FROM org
    AND t.request_params->'_media_request_v1'->'origin'->>'project_id'=d.id::text
    AND t.request_params->'_media_request_v1'->'origin'->>'generation_run_id'=d.run_state->>'run_id'
    AND t.status NOT IN ('completed','failed','cancelled')) THEN
  RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000'; END IF;
 IF jsonb_typeof(p_plans)<>'array' OR jsonb_array_length(p_plans)<>(CASE WHEN d.content_type='default' THEN 2 ELSE 1 END) THEN
  RAISE EXCEPTION 'DETAIL_PLAN_INVALID' USING ERRCODE='22023'; END IF;
 FOR entry IN SELECT value FROM jsonb_array_elements(p_plans) LOOP
  IF entry->>'project_id' IS DISTINCT FROM d.id::text OR entry->>'user_id' IS DISTINCT FROM actor::text
   OR entry->>'org_id' IS DISTINCT FROM org::text OR entry->>'generation_run_id' IS DISTINCT FROM p_request_id::text
   OR (entry->>'image_count')::int<>(CASE WHEN d.content_type='default' THEN 7 ELSE d.image_count END)
   OR entry->'model_settings'->>'model' IS DISTINCT FROM d.prompt_model THEN
   RAISE EXCEPTION 'DETAIL_PLAN_INVALID' USING ERRCODE='22023'; END IF;
  INSERT INTO public.ecom_image_plans(id,user_id,org_id,source_kind,project_id,generation_run_id,invocation_key,input_digest,
    status,current_stage,image_count,input_snapshot,prompt_versions,model_settings,target_size)
   VALUES((entry->>'id')::uuid,actor,org,'detail_project',d.id,p_request_id,entry->>'invocation_key',entry->>'input_digest',
    'planning',1,(entry->>'image_count')::int,entry->'input_snapshot',entry->'prompt_versions',entry->'model_settings',entry->'target_size');
 END LOOP;
 UPDATE public.detail_projects SET status='analyzing',version=version+1,updated_at=NOW(),
  run_state=jsonb_build_object('run_id',p_request_id,'request_id',p_request_id,'started_at',NOW()) WHERE id=d.id RETURNING * INTO d;
 RETURN to_jsonb(d);
END $$;

DROP FUNCTION public.accept_claimed_detail_group(UUID,UUID,JSONB,UUID,UUID),
 public.finish_detail_acceptance_error(UUID,UUID,JSONB),
 public.claim_detail_acceptance(UUID,UUID,BIGINT),
 public.detail_acceptance_live(public.ecom_image_plans,UUID);
ALTER TABLE public.ecom_image_plans DROP COLUMN acceptance_guard;
DROP FUNCTION public.control_detail_execution(UUID,UUID,UUID,TEXT,UUID,BIGINT);
DROP TRIGGER detail_first_failure ON public.ecom_image_plans;
DROP FUNCTION public.detail_failure_clock();
DROP FUNCTION public.detail_admission_error(public.ecom_image_plans),public.detail_progress(public.ecom_image_plans),
 public.detail_unresolved(JSONB);
DROP TABLE public.detail_execution_controls;
ALTER TABLE public.ecom_image_plans DROP COLUMN execution_guard;

CREATE OR REPLACE FUNCTION public.claim_ecom_image_plan(
    p_plan_id UUID, p_parent_task_id UUID, p_lease_token UUID, p_lease_seconds INTEGER
) RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; t public.tasks%ROWTYPE;
BEGIN
    IF SESSION_USER <> 'everydayai' OR current_setting('app.access_kind', TRUE) NOT IN ('runtime','runtime_admin')
       OR p_lease_token IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 600 THEN
        RAISE EXCEPTION 'ECOM_PLAN_SCOPE_DENIED' USING ERRCODE='42501';
    END IF;
    SELECT * INTO p FROM public.ecom_image_plans WHERE id=p_plan_id FOR UPDATE;
    SELECT * INTO t FROM public.tasks WHERE id=p_parent_task_id FOR UPDATE;
    IF p.id IS NULL OR p.user_id IS DISTINCT FROM NULLIF(current_setting('app.actor_user_id',TRUE),'')::uuid
       OR p.org_id IS DISTINCT FROM NULLIF(current_setting('app.org_id',TRUE),'')::uuid
       OR (p.source_kind='chat' AND (t.id IS NULL OR p.parent_task_id IS DISTINCT FROM p_parent_task_id
          OR t.user_id IS DISTINCT FROM p.user_id OR t.org_id IS DISTINCT FROM p.org_id
          OR t.conversation_id IS DISTINCT FROM p.conversation_id OR t.status<>'running'))
       OR (p.source_kind='detail_project' AND (p_parent_task_id IS NOT NULL OR NOT EXISTS(
          SELECT 1 FROM public.detail_projects d WHERE d.id=p.project_id AND d.user_id=p.user_id
          AND d.org_id IS NOT DISTINCT FROM p.org_id AND d.run_state->>'run_id'=p.generation_run_id::text
          AND d.status IN ('analyzing','plan_ready','generating')))) THEN
        RAISE EXCEPTION 'ECOM_PLAN_PARENT_DENIED' USING ERRCODE='42501';
    END IF;
    IF p.status IN ('ready','needs_input','insufficient','cancelled') THEN
        RETURN jsonb_build_object('claimed',false,'status',p.status,'row_version',p.row_version);
    END IF;
    IF p.lease_expires_at > NOW() AND p.lease_token IS DISTINCT FROM p_lease_token THEN
        RETURN jsonb_build_object('claimed',false,'status',p.status,'row_version',p.row_version);
    END IF;
    UPDATE public.ecom_image_plans SET status=CASE WHEN p.status='failed' THEN 'planning' ELSE p.status END,
        lease_token=p_lease_token,
        lease_expires_at=NOW()+make_interval(secs=>p_lease_seconds),updated_at=NOW(),row_version=row_version+1
        WHERE id=p_plan_id;
    RETURN jsonb_build_object('claimed',true,'status',CASE WHEN p.status='failed' THEN 'planning' ELSE p.status END,
        'current_stage',p.current_stage,
        'row_version',p.row_version+1,'stage_outputs',p.stage_outputs,'stage_attempts',p.stage_attempts);
END $$;

CREATE OR REPLACE FUNCTION public.reserve_ecom_plan_attempt(
    p_plan_id UUID,p_lease_token UUID,p_attempt_id UUID,p_stage INTEGER,p_wall_seconds INTEGER,p_position INTEGER
) RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; r public.ecom_image_plans%ROWTYPE; t public.tasks%ROWTYPE;
        root_id UUID; state JSONB; attempts JSONB; n INTEGER; reset_window BOOLEAN; count_key TEXT; position INTEGER;
BEGIN
    -- Use the project → root → plan order for every concurrent position receipt.
    IF p_stage=3 AND EXISTS(SELECT 1 FROM public.ecom_image_plans WHERE id=p_plan_id
       AND source_kind='detail_project' AND prompt_versions->>'stage_three_delivery_version'='ecom-prompts.v5') THEN
        PERFORM public.lock_ecom_format_plan(p_plan_id);
    END IF;
    SELECT COALESCE(root_plan_id,id) INTO root_id FROM public.ecom_image_plans WHERE id=p_plan_id;
    SELECT * INTO r FROM public.ecom_image_plans WHERE id=root_id FOR UPDATE;
    SELECT * INTO p FROM public.ecom_image_plans WHERE id=p_plan_id FOR UPDATE;
    SELECT * INTO t FROM public.tasks WHERE id=p.parent_task_id;
    IF SESSION_USER <> 'everydayai' OR current_setting('app.access_kind',TRUE) <> 'runtime'
       OR p.id IS NULL OR r.id IS NULL OR r.user_id IS DISTINCT FROM p.user_id OR r.org_id IS DISTINCT FROM p.org_id
       OR r.conversation_id IS DISTINCT FROM p.conversation_id
       OR p.user_id IS DISTINCT FROM NULLIF(current_setting('app.actor_user_id',TRUE),'')::uuid
       OR p.org_id IS DISTINCT FROM NULLIF(current_setting('app.org_id',TRUE),'')::uuid
       OR (p.source_kind='chat' AND (t.id IS NULL OR t.status <> 'running')) OR p_lease_token IS NULL OR p.lease_token IS DISTINCT FROM p_lease_token
       OR p.lease_expires_at IS NULL OR p.lease_expires_at < NOW() OR p.status <> 'planning' OR p.current_stage IS DISTINCT FROM p_stage
       OR p_stage IS NULL OR p_attempt_id IS NULL OR p_wall_seconds IS NULL OR p_wall_seconds NOT BETWEEN 1 AND (CASE WHEN p.source_kind='detail_project' THEN 1800 ELSE 600 END) THEN
        RAISE EXCEPTION 'ECOM_PLAN_LEASE_LOST' USING ERRCODE='55000';
    END IF;
    state=r.recovery_state;
    reset_window=COALESCE((t.request_params->'_ecom_workflow'->>'reset_window')::boolean,false)
        AND t.request_params->'_ecom_workflow'->>'window_task_id'=t.id::text
        AND state->>'window_task_id' IS DISTINCT FROM t.id::text;
    IF state->>'window_task_id' IS NULL AND jsonb_array_length(r.stage_attempts)>0 AND NOT reset_window THEN
        RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000';
    END IF;
    IF state->>'window_task_id' IS NULL OR reset_window THEN
        state=jsonb_build_object('version',1,'window_task_id',COALESCE(t.id,p.generation_run_id),'deadline',NOW()+make_interval(secs=>p_wall_seconds),
            'counts','{}'::jsonb,'attempts','{}'::jsonb);
    END IF;
    -- Only an unstarted page window may begin its clock on actual reservation.
    IF p.source_kind='detail_project' AND state->>'pending_start'='true'
       AND state->>'deadline' IS NULL AND COALESCE(state->'attempts','{}')='{}'::jsonb THEN
        state=(state-'pending_start')||jsonb_build_object('deadline',NOW()+make_interval(secs=>p_wall_seconds));
    END IF;
    attempts=COALESCE(state->'attempts','{}'::jsonb);
    IF attempts ? p_attempt_id::text THEN
        RETURN jsonb_build_object('outcome','replay','attempt',attempts->p_attempt_id::text);
    END IF;
    IF (state->>'deadline')::timestamptz <= NOW() THEN
        RAISE EXCEPTION 'ECOM_PLAN_PARENT_BUDGET_EXHAUSTED' USING ERRCODE='55000';
    END IF;
    count_key=p_stage::text;
    IF p_stage=3 AND p.prompt_versions->>'stage_three_delivery_version'='ecom-prompts.v5' THEN
        position=COALESCE(p_position,(p.stage_drafts->'3'->>'current_position')::integer);
        IF position IS NULL OR position NOT BETWEEN 0 AND p.image_count
           OR p.stage_drafts->'3'->>'delivery_version' IS DISTINCT FROM 'ecom-prompts.v5'
           OR (position>0 AND p.stage_drafts->'3'->'positions'->position::text->>'prompt' IS NOT NULL)
           OR (position=0 AND (p_position IS DISTINCT FROM 0 OR NOT EXISTS (
               SELECT 1 FROM jsonb_each(p.stage_drafts->'3'->'positions') d
               WHERE jsonb_typeof(d.value->'review_signal')='object')
               OR EXISTS (SELECT 1 FROM jsonb_each(p.stage_drafts->'3'->'positions') d
               WHERE d.value->>'prompt' IS NULL))) THEN
            RAISE EXCEPTION 'ECOM_PLAN_POSITION_INVALID' USING ERRCODE='22023';
        END IF;
        count_key='3:'||position::text;
    ELSIF p_position IS NOT NULL THEN
        RAISE EXCEPTION 'ECOM_PLAN_POSITION_INVALID' USING ERRCODE='22023';
    END IF;
    IF EXISTS(SELECT 1 FROM jsonb_each(attempts) x
              WHERE x.value->>'outcome' IN ('started','uncertain')
              AND (position IS NULL OR position=0 OR x.value->>'position' IS NULL
                   OR x.value->>'position' IN (position::text,'0'))) THEN
        RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000';
    END IF;
    n=COALESCE((state->'counts'->>count_key)::integer,0);
    IF n>=3 THEN RAISE EXCEPTION 'ECOM_PLAN_RETRY_EXHAUSTED' USING ERRCODE='55000'; END IF;
    state=jsonb_set(state,ARRAY['counts',count_key],to_jsonb(n+1));
    state=jsonb_set(state,ARRAY['attempts',p_attempt_id::text],jsonb_build_object(
        'stage',p_stage,'plan_id',p.id,'outcome','started','started_at',NOW(),'ordinal',n+1,'position',position));
    UPDATE public.ecom_image_plans SET recovery_state=state,updated_at=NOW() WHERE id=root_id;
    RETURN jsonb_build_object('outcome','execute','attempt_id',p_attempt_id,'ordinal',n+1,
        'remaining_attempts',2-n,'deadline',state->>'deadline');
END $$;

CREATE OR REPLACE FUNCTION public.renew_detail_page_plan(p_plan_id UUID,p_lease_token UUID)
RETURNS BOOLEAN LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 IF SESSION_USER<>'everydayai' OR current_setting('app.access_kind',true) IS DISTINCT FROM 'runtime'
  OR p_lease_token IS NULL THEN RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 UPDATE public.ecom_image_plans p SET lease_expires_at=NOW()+interval '600 seconds'
  WHERE p.id=p_plan_id AND p.source_kind='detail_project' AND p.status='planning'
  AND p.lease_token=p_lease_token AND p.lease_expires_at>NOW()
  AND p.user_id=NULLIF(current_setting('app.actor_user_id',true),'')::uuid
  AND p.org_id IS NOT DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid
  AND EXISTS(SELECT 1 FROM public.detail_projects d WHERE d.id=p.project_id AND d.user_id=p.user_id
   AND d.org_id IS NOT DISTINCT FROM p.org_id AND d.run_state->>'run_id'=p.generation_run_id::text
   AND d.status IN ('analyzing','plan_ready','generating'));
 RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.claim_detail_delivery_retry(p_plan_id UUID,p_key TEXT,p_source TEXT,p_token UUID,
 p_reason TEXT,p_blocked BOOLEAN DEFAULT FALSE)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; j JSONB; source public.tasks%ROWTYPE; latest UUID; delay INTEGER;
BEGIN
 p=public.lock_detail_delivery_plan(p_plan_id);
 IF p_token IS NULL OR p_blocked IS NULL OR p_reason IS NULL OR length(p_reason)>128
  OR p_source IS NULL OR length(p_source)>200 OR p_key IS NULL THEN
  RAISE EXCEPTION 'DETAIL_RETRY_INVALID' USING ERRCODE='22023'; END IF;
 IF p_key='plan' THEN
  IF p.status<>'failed' OR p.lease_expires_at>NOW()
   OR p_source IS DISTINCT FROM (COALESCE(p.recovery_state->>'window_task_id','initial')||':'||jsonb_array_length(p.stage_attempts)::text||':'||p.current_stage::text) THEN
   RETURN jsonb_build_object('outcome','stale'); END IF;
 ELSIF p_key='acceptance' THEN
  IF p.status<>'ready' OR p.recovery_state->'acceptance_error' IS NULL
   OR p_source IS DISTINCT FROM p.recovery_state->'acceptance_error'->>'attempt_id' THEN
   RETURN jsonb_build_object('outcome','stale'); END IF;
 ELSIF p_key ~ '^image:[0-9a-f-]{36}$' THEN
  SELECT * INTO source FROM public.tasks WHERE id=p_source::uuid;
  IF source.id IS NULL OR source.user_id IS DISTINCT FROM p.user_id OR source.org_id IS DISTINCT FROM p.org_id
   OR source.status<>'failed' OR source.request_params->'_media_lifecycle_v1'->>'phase' IS DISTINCT FROM 'published'
   OR source.request_params->'_media_request_v1'->'origin'->'plan_source'->>'plan_id' IS DISTINCT FROM p.id::text
   OR source.request_params->'_media_request_v1'->'origin'->>'generation_run_id' IS DISTINCT FROM p.generation_run_id::text
   OR p_key IS DISTINCT FROM 'image:'||(source.request_params->'_media_request_v1'->'origin'->'plan_source'->>'item_id') THEN
   RETURN jsonb_build_object('outcome','stale'); END IF;
  SELECT t.id INTO latest FROM public.tasks t
   WHERE t.user_id=p.user_id AND t.org_id IS NOT DISTINCT FROM p.org_id
   AND t.request_params->'_media_request_v1'->'origin'->'plan_source'->>'plan_id'=p.id::text
   AND t.request_params->'_media_request_v1'->'origin'->'plan_source'->>'item_id'=substring(p_key from 7)
   ORDER BY t.created_at DESC,t.id DESC LIMIT 1;
  IF latest IS DISTINCT FROM source.id THEN RETURN jsonb_build_object('outcome','stale'); END IF;
 ELSE RAISE EXCEPTION 'DETAIL_RETRY_INVALID' USING ERRCODE='22023'; END IF;
 j=COALESCE(p.delivery_recovery->p_key,'{}'::jsonb);
 IF p_blocked THEN
  j=j||jsonb_build_object('status','blocked','source',p_source,'reason',
   CASE WHEN j->>'source'=p_source AND j->>'status'='blocked' THEN COALESCE(j->>'reason',p_reason) ELSE p_reason END);
 ELSIF j->>'source' IS DISTINCT FROM p_source OR j->>'status'='blocked' THEN
  delay=LEAST(300,5*(2^LEAST(COALESCE((j->>'attempts')::int,0),6))::int);
  j=jsonb_build_object('status','waiting','source',p_source,'reason',p_reason,'request_id',gen_random_uuid(),
   'attempts',COALESCE((j->>'attempts')::int,0),'next_retry_at',NOW()+make_interval(secs=>delay));
 ELSIF j->>'status'='waiting' AND (j->>'next_retry_at')::timestamptz<=NOW()
  OR j->>'status'='running' AND (j->>'lease_expires_at')::timestamptz<=NOW() THEN
  j=j||jsonb_build_object('status','running','claim_token',p_token,'lease_expires_at',NOW()+interval '60 seconds',
   'attempts',COALESCE((j->>'attempts')::int,0)+1);
  UPDATE public.ecom_image_plans SET delivery_recovery=jsonb_set(delivery_recovery,ARRAY[p_key],j) WHERE id=p.id;
  RETURN j||jsonb_build_object('outcome','execute');
 END IF;
 UPDATE public.ecom_image_plans SET delivery_recovery=jsonb_set(delivery_recovery,ARRAY[p_key],j) WHERE id=p.id;
 RETURN j||jsonb_build_object('outcome','waiting');
END $$;

CREATE OR REPLACE FUNCTION public.resume_detail_page_plan(p_project_id UUID,p_plan_id UUID,p_request_id UUID)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; d public.detail_projects%ROWTYPE; state JSONB;
BEGIN
 IF SESSION_USER<>'everydayai' OR current_setting('app.access_kind',true) IS DISTINCT FROM 'runtime' OR p_request_id IS NULL THEN RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 SELECT * INTO d FROM public.detail_projects WHERE id=p_project_id AND user_id=NULLIF(current_setting('app.actor_user_id',true),'')::uuid
  AND org_id IS NOT DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid FOR UPDATE;
 SELECT * INTO p FROM public.ecom_image_plans WHERE id=p_plan_id AND project_id=p_project_id FOR UPDATE;
 IF d.id IS NULL OR p.id IS NULL OR p.source_kind<>'detail_project' OR p.user_id<>d.user_id
  OR p.org_id IS DISTINCT FROM d.org_id OR d.status='archived' OR d.run_state->>'run_id' IS DISTINCT FROM p.generation_run_id::text THEN
  RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 IF p.recovery_state->>'resume_request_id'=p_request_id::text THEN RETURN to_jsonb(p); END IF;
 IF p.status='ready' THEN
  UPDATE public.ecom_image_plans SET recovery_state=(recovery_state-'acceptance_error')||jsonb_build_object('resume_request_id',p_request_id),updated_at=NOW() WHERE id=p.id;
 ELSIF p.status='failed' AND (p.lease_expires_at IS NULL OR p.lease_expires_at<=NOW()) THEN
  IF EXISTS(SELECT 1 FROM jsonb_each(COALESCE(p.recovery_state->'attempts','{}')) a
   WHERE a.value->>'outcome'='started' OR (a.value->>'outcome'='uncertain' AND NOT public.detail_attempt_is_closed_timeout(a.value))) THEN
   RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000'; END IF;
  state=jsonb_build_object('version',1,'window_task_id',p_request_id,
   'pending_start',true,
   'counts','{}'::jsonb,'attempts','{}'::jsonb,'resume_request_id',p_request_id,
   'previous_windows',COALESCE(p.recovery_state->'previous_windows','[]')||jsonb_build_array(p.recovery_state-'previous_windows'));
  UPDATE public.ecom_image_plans SET status='planning',lease_token=NULL,lease_expires_at=NULL,recovery_state=state,updated_at=NOW() WHERE id=p.id;
 ELSE RAISE EXCEPTION 'DETAIL_PLAN_NOT_RETRYABLE' USING ERRCODE='55000'; END IF;
 UPDATE public.detail_projects SET status='analyzing',updated_at=NOW() WHERE id=d.id;
 RETURN jsonb_build_object('status','resumed');
END $$;

CREATE OR REPLACE FUNCTION public.resume_detail_delivery_plan(p_plan_id UUID,p_token UUID)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; j JSONB; state JSONB;
BEGIN
 p=public.lock_detail_delivery_plan(p_plan_id); j=p.delivery_recovery->'plan';
 IF p_token IS NULL OR j->>'status' IS DISTINCT FROM 'running'
  OR j->>'claim_token' IS DISTINCT FROM p_token::text OR (j->>'lease_expires_at')::timestamptz IS NULL
  OR (j->>'lease_expires_at')::timestamptz<=NOW() THEN
  RAISE EXCEPTION 'DETAIL_PLAN_NOT_RETRYABLE' USING ERRCODE='55000'; END IF;
 IF p.status='planning' AND p.recovery_state->>'window_task_id'=j->>'request_id' THEN
  RETURN jsonb_build_object('status','resumed'); END IF;
 IF p.status<>'failed' OR p.lease_expires_at>NOW() THEN
  RAISE EXCEPTION 'DETAIL_PLAN_NOT_RETRYABLE' USING ERRCODE='55000'; END IF;
 -- Keep uncertain provider usage uncertain. This new delivery window is explicitly platform-backed.
 state=jsonb_build_object('version',1,'window_task_id',j->>'request_id',
  'pending_start',true,
  'counts','{}'::jsonb,'attempts','{}'::jsonb,'resume_request_id',j->>'request_id',
  'previous_windows',COALESCE(p.recovery_state->'previous_windows','[]')||jsonb_build_array(
   (p.recovery_state-'previous_windows')||jsonb_build_object('retry_cost','platform')));
 UPDATE public.ecom_image_plans SET status='planning',lease_token=NULL,lease_expires_at=NULL,recovery_state=state,
  updated_at=NOW() WHERE id=p.id;
 UPDATE public.detail_projects SET status='analyzing',updated_at=NOW() WHERE id=p.project_id;
 RETURN jsonb_build_object('status','resumed');
END $$;

RESET ROLE;
