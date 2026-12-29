-- The project lock serializes admission with controls; a committed model reservation
-- or image INSERT is already in flight. Receipts and credit settlement stay live.
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.ecom_image_plans ADD COLUMN acceptance_guard JSONB NOT NULL DEFAULT '{}',
 ADD COLUMN execution_guard JSONB NOT NULL DEFAULT '{}'
 CHECK (jsonb_typeof(execution_guard)='object' AND
        COALESCE(execution_guard->>'state','active') IN ('active','manual','paused','terminated'));

-- Do not grow the hot row with manual operations. A replay returns the original
-- result even if a different control has since advanced the epoch.
CREATE TABLE public.detail_execution_controls (
 plan_id UUID NOT NULL REFERENCES public.ecom_image_plans(id),
 run_id UUID NOT NULL, actor_id UUID NOT NULL, org_id UUID,
 request_id UUID NOT NULL, action TEXT NOT NULL CHECK(action IN ('pause','resume','terminate')),
 expected_epoch BIGINT NOT NULL, result JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY(plan_id,request_id)
);
ALTER TABLE public.detail_execution_controls ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.detail_execution_controls FORCE ROW LEVEL SECURITY;
CREATE POLICY detail_control_actor ON public.detail_execution_controls FOR ALL TO everydayai USING (
 current_setting('app.access_kind',true)='runtime'
 AND actor_id=NULLIF(current_setting('app.actor_user_id',true),'')::uuid
 AND org_id IS NOT DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM public.ecom_image_plans p WHERE p.id=plan_id
  AND p.user_id=actor_id AND p.generation_run_id=run_id AND p.source_kind='detail_project')
);
GRANT SELECT,INSERT ON public.detail_execution_controls TO everydayai;

CREATE FUNCTION public.detail_unresolved(state JSONB)
RETURNS BOOLEAN LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT COALESCE(jsonb_path_exists(state,
    '$.attempts.* ? (@.outcome == "started" || @.outcome == "uncertain")')
  OR jsonb_path_exists(state,
    '$.previous_windows[*].attempts.* ? (@.outcome == "started" || @.outcome == "uncertain")'),false)
$$;

-- Progress derives only from persisted artifacts, not leases, scans or window IDs.
CREATE FUNCTION public.detail_progress(p public.ecom_image_plans)
RETURNS INTEGER LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT (p.current_stage::int * 100) + count(*)::int
 FROM jsonb_each(p.stage_drafts#>'{3,positions}') pos
 WHERE pos.value->>'prompt' IS NOT NULL AND pos.value->>'attempt_id' IS NOT NULL
$$;

CREATE FUNCTION public.detail_admission_error(p public.ecom_image_plans)
RETURNS TEXT LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE g JSONB:=p.execution_guard; retry JSONB:=p.delivery_recovery->'plan';
BEGIN
 IF COALESCE(g->>'state','active')<>'active' THEN RETURN 'DETAIL_EXECUTION_BLOCKED'; END IF;
 IF g->>'manual_grant' IS NOT NULL THEN
  IF (g->>'manual_deadline')::timestamptz<=clock_timestamp() OR g ? 'manual_lease' THEN
   RETURN 'DETAIL_RETRY_LIMIT'; END IF;
 ELSE
  -- A fifth recovery that already consumed its token may claim exactly once.
  IF (COALESCE((retry->>'attempts')::int,0)>=5
     OR COALESCE(jsonb_array_length(p.recovery_state->'previous_windows'),0)>=5)
     AND NOT (p.status='planning' AND g ? 'final_window'
       AND g->>'final_window' IS NOT DISTINCT FROM p.recovery_state->>'window_task_id') THEN
   RETURN 'DETAIL_RETRY_LIMIT'; END IF;
  IF COALESCE((g->>'deadline')::timestamptz,(retry->>'deadline')::timestamptz,
     CASE WHEN (retry->>'attempts')::int>0 OR p.recovery_state ? 'previous_windows'
       THEN p.created_at+interval '60 minutes' END)<=clock_timestamp() THEN
   RETURN 'DETAIL_RETRY_DEADLINE'; END IF;
  IF (g->>'no_progress')::int>=3 AND (g->>'progress')::int>=public.detail_progress(p)
   THEN RETURN 'DETAIL_NO_PROGRESS'; END IF;
 END IF;
 IF public.detail_unresolved(p.recovery_state) THEN RETURN 'ECOM_PLAN_EXECUTION_UNCERTAIN'; END IF;
 RETURN NULL;
END $$;

-- Set once, even on preflight failure before the first model reservation.
CREATE FUNCTION public.detail_failure_clock()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 NEW.execution_guard=NEW.execution_guard||jsonb_build_object('deadline',clock_timestamp()+interval '60 minutes');
 RETURN NEW;
END $$;
CREATE TRIGGER detail_first_failure BEFORE UPDATE OF status ON public.ecom_image_plans
 FOR EACH ROW WHEN (NEW.source_kind='detail_project' AND NEW.status='failed'
  AND NOT (NEW.execution_guard ? 'deadline')) EXECUTE FUNCTION public.detail_failure_clock();

REVOKE ALL ON FUNCTION public.detail_failure_clock(),public.detail_unresolved(JSONB),
 public.detail_progress(public.ecom_image_plans),public.detail_admission_error(public.ecom_image_plans) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.detail_unresolved(JSONB),
 public.detail_progress(public.ecom_image_plans),public.detail_admission_error(public.ecom_image_plans) TO everydayai;

CREATE OR REPLACE FUNCTION public.claim_ecom_image_plan(
    p_plan_id UUID, p_parent_task_id UUID, p_lease_token UUID, p_lease_seconds INTEGER
) RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; t public.tasks%ROWTYPE;
        g JSONB; reason TEXT; progress INTEGER;
BEGIN
    IF SESSION_USER <> 'everydayai' OR current_setting('app.access_kind', TRUE) NOT IN ('runtime','runtime_admin')
       OR p_lease_token IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 600 THEN
        RAISE EXCEPTION 'ECOM_PLAN_SCOPE_DENIED' USING ERRCODE='42501';
    END IF;
    IF EXISTS(SELECT 1 FROM public.ecom_image_plans WHERE id=p_plan_id AND source_kind='detail_project') THEN
        p=public.lock_ecom_format_plan(p_plan_id);
    ELSE
        SELECT * INTO p FROM public.ecom_image_plans WHERE id=p_plan_id FOR UPDATE;
    END IF;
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
    IF p.source_kind='detail_project' THEN
        -- A second worker's earlier planning snapshot cannot reopen a failed group.
        IF p.status<>'planning' OR p.lease_expires_at>clock_timestamp() OR p_lease_seconds IS NULL THEN
            RETURN jsonb_build_object('claimed',false,'status',p.status,'row_version',p.row_version);
        END IF;
        g=p.execution_guard-'final_window';
        reason=public.detail_admission_error(p);
        IF reason IS NOT NULL THEN
            IF reason<>'DETAIL_EXECUTION_BLOCKED' THEN
                UPDATE public.ecom_image_plans SET execution_guard=g||jsonb_build_object(
                    'state','manual','reason',reason,'epoch',COALESCE((g->>'epoch')::bigint,0)+1) WHERE id=p.id;
            END IF;
            RETURN jsonb_build_object('claimed',false,'status',p.status,'reason',reason,'row_version',p.row_version);
        END IF;
        progress=public.detail_progress(p);
        g=g||jsonb_build_object('progress',progress,'no_progress',1+
            CASE WHEN (g->>'progress')::int=progress THEN (g->>'no_progress')::int ELSE 0 END,
            'claims',COALESCE((g->>'claims')::bigint,0)+1,'lease_epoch',COALESCE((g->>'epoch')::bigint,0));
        IF g ? 'manual_grant' THEN g=g||jsonb_build_object('manual_lease',p_lease_token); END IF;
        UPDATE public.ecom_image_plans SET lease_token=p_lease_token,execution_guard=g,
            lease_expires_at=clock_timestamp()+make_interval(secs=>p_lease_seconds),
            updated_at=NOW(),row_version=row_version+1 WHERE id=p.id;
        RETURN jsonb_build_object('claimed',true,'status',p.status,'current_stage',p.current_stage,
            'row_version',p.row_version+1,'stage_outputs',p.stage_outputs);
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
    IF EXISTS(SELECT 1 FROM public.ecom_image_plans WHERE id=p_plan_id
       AND source_kind='detail_project') THEN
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
    IF p.source_kind='detail_project' THEN
        IF p.lease_expires_at<=clock_timestamp() THEN
            RAISE EXCEPTION 'ECOM_PLAN_LEASE_LOST' USING ERRCODE='55000';
        END IF;
        IF (state->>'deadline')::timestamptz<=clock_timestamp() THEN
            RAISE EXCEPTION 'ECOM_PLAN_PARENT_BUDGET_EXHAUSTED' USING ERRCODE='55000';
        END IF;
        IF COALESCE(p.execution_guard->>'state','active')<>'active'
           OR p.execution_guard->>'lease_epoch' IS DISTINCT FROM COALESCE(p.execution_guard->>'epoch','0')
           OR COALESCE(p.execution_guard->>'manual_deadline',p.execution_guard->>'deadline')::timestamptz<=clock_timestamp() THEN
            RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000';
        END IF;
        -- Concurrent live positions in the current lease are checked above.
        IF public.detail_unresolved(state-'attempts')
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(state->'previous_windows') w
                       WHERE w.value->'attempts' ? p_attempt_id::text) THEN
            RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000';
        END IF;
        IF COALESCE((state->'counts'->>count_key)::int,0)
           + COALESCE((SELECT SUM((w.value->'counts'->>count_key)::int)
                       FROM jsonb_array_elements(state->'previous_windows') w),0)
           >= 5+COALESCE((p.execution_guard->>'manual_count')::int,0) THEN
            RAISE EXCEPTION 'ECOM_PLAN_RETRY_EXHAUSTED' USING ERRCODE='55000';
        END IF;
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
 UPDATE public.ecom_image_plans p SET lease_expires_at=clock_timestamp()+interval '600 seconds'
  WHERE p.id=p_plan_id AND p.source_kind='detail_project' AND p.status='planning'
  AND ((COALESCE(p.execution_guard->>'state','active')='active'
     AND COALESCE((p.execution_guard->>'manual_deadline')::timestamptz,
       (p.execution_guard->>'deadline')::timestamptz,'infinity'::timestamptz)>clock_timestamp())
    OR EXISTS(SELECT 1 FROM jsonb_each(p.recovery_state->'attempts') a WHERE a.value->>'outcome'='started'))
  AND p.lease_token=p_lease_token AND p.lease_expires_at>clock_timestamp()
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
 g JSONB; reason TEXT; cutoff TIMESTAMPTZ; count_so_far INTEGER;
 progress INTEGER; stagnant INTEGER;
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

 g=p.execution_guard;
 IF COALESCE(g->>'state','active')<>'active' OR (j->>'status'='blocked' AND j->>'source'=p_source) THEN
  RETURN jsonb_build_object('outcome','blocked','reason',COALESCE(g->>'reason',j->>'reason'));
 END IF;
 IF j->>'source'=p_source AND j->>'status'='running' AND (j->>'lease_expires_at')::timestamptz>clock_timestamp() THEN
  RETURN jsonb_build_object('outcome','waiting');
 END IF;
 count_so_far=COALESCE((j->>'attempts')::int,0);
 cutoff=COALESCE((j->>'deadline')::timestamptz,
    CASE WHEN p_key='plan' THEN (g->>'deadline')::timestamptz END,
    CASE WHEN count_so_far>0 THEN p.created_at ELSE clock_timestamp() END + interval '60 minutes');
 -- Lease expiry before a worker even opens the next planning window also
 -- consumes a no-progress opportunity. Track this independently of preflight.
 progress=CASE WHEN p_key='plan' THEN public.detail_progress(p) ELSE 0 END;
 stagnant=CASE WHEN (j->>'progress')::int=progress THEN COALESCE((j->>'stagnant')::int,0)
               WHEN p_key<>'plan' THEN count_so_far ELSE 0 END;
 IF p_key='plan' THEN reason=public.detail_admission_error(p); END IF;
 IF reason IS NULL THEN
  IF count_so_far>=5 THEN reason='DETAIL_RETRY_LIMIT';
  ELSIF cutoff<=clock_timestamp() THEN reason='DETAIL_RETRY_DEADLINE';
  ELSIF stagnant>=3 THEN reason='DETAIL_NO_PROGRESS';
  END IF;
 END IF;
 IF p_blocked OR reason IS NOT NULL THEN
  IF p_key='plan' AND reason IS NOT NULL THEN
   g=g||jsonb_build_object('state','manual','reason',reason,'epoch',COALESCE((g->>'epoch')::bigint,0)+1);
  END IF;
  j=j||jsonb_build_object('status','blocked','source',p_source,'reason',COALESCE(reason,p_reason));
 ELSIF j->>'source' IS DISTINCT FROM p_source THEN
  delay=LEAST(300,5*(2^LEAST(count_so_far,6))::int);
  j=jsonb_build_object('status','waiting','source',p_source,'reason',p_reason,'request_id',gen_random_uuid(),
     'attempts',count_so_far,'progress',progress,'stagnant',stagnant,
     'deadline',cutoff,'next_retry_at',clock_timestamp()+make_interval(secs=>delay));
 ELSIF (j->>'status'='waiting' AND (j->>'next_retry_at')::timestamptz<=clock_timestamp())
    OR (j->>'status'='running' AND (j->>'lease_expires_at')::timestamptz<=clock_timestamp()) THEN
  j=j||jsonb_build_object('status','running','claim_token',p_token,'deadline',cutoff,
    'lease_expires_at',LEAST(cutoff,clock_timestamp()+interval '60 seconds'),
    'attempts',count_so_far+1,'progress',progress,'stagnant',stagnant+1,
    'epoch',COALESCE((g->>'epoch')::bigint,0));
  UPDATE public.ecom_image_plans SET delivery_recovery=jsonb_set(delivery_recovery,ARRAY[p_key],j) WHERE id=p.id;
  RETURN j||jsonb_build_object('outcome','execute');
 ELSE
  RETURN jsonb_build_object('outcome','waiting');
 END IF;
 UPDATE public.ecom_image_plans SET delivery_recovery=jsonb_set(delivery_recovery,ARRAY[p_key],j),
  execution_guard=g WHERE id=p.id;
 RETURN j||jsonb_build_object('outcome',CASE WHEN j->>'status'='blocked' THEN 'blocked' ELSE 'waiting' END);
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
 IF p.recovery_state->>'resume_request_id'=p_request_id::text
  OR EXISTS(SELECT 1 FROM jsonb_array_elements(p.recovery_state->'previous_windows') w
             WHERE w.value->>'resume_request_id'=p_request_id::text) THEN
  RETURN jsonb_build_object('status','resumed'); END IF;
 IF COALESCE(p.execution_guard->>'state','active')<>'active' THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 IF p.status='ready' AND p.delivery_recovery#>>'{acceptance,request_id}'=p_request_id::text
   AND (p.delivery_recovery#>>'{acceptance,status}' IS DISTINCT FROM 'running'
     OR p.delivery_recovery#>>'{acceptance,epoch}' IS DISTINCT FROM COALESCE(p.execution_guard->>'epoch','0')
     OR (p.delivery_recovery#>>'{acceptance,lease_expires_at}')::timestamptz<=clock_timestamp()) THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 IF p.status='ready' THEN
  UPDATE public.ecom_image_plans SET acceptance_guard=CASE WHEN acceptance_guard->>'status'='running'
    THEN acceptance_guard||'{"status":"superseded"}'::jsonb ELSE acceptance_guard END,
    recovery_state=(recovery_state-'acceptance_error')||jsonb_build_object('resume_request_id',p_request_id),updated_at=NOW() WHERE id=p.id;
 ELSIF p.status='failed' AND (p.lease_expires_at IS NULL OR p.lease_expires_at<=NOW()) THEN
  IF public.detail_unresolved(p.recovery_state) THEN
   RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000'; END IF;
  IF public.detail_admission_error(p) IS NOT NULL THEN
   RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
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
 IF COALESCE(p.execution_guard->>'state','active')<>'active'
    OR j->>'epoch' IS DISTINCT FROM COALESCE(p.execution_guard->>'epoch','0')
    OR (j->>'deadline')::timestamptz<=clock_timestamp()
    OR (j->>'lease_expires_at')::timestamptz<=clock_timestamp()
    OR j->>'source' IS DISTINCT FROM (COALESCE(p.recovery_state->>'window_task_id','initial')||':'||
         jsonb_array_length(p.stage_attempts)::text||':'||p.current_stage::text) THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 IF public.detail_unresolved(p.recovery_state) THEN
  RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000'; END IF;
 state=jsonb_build_object('version',1,'window_task_id',j->>'request_id',
  'pending_start',true,
  'counts','{}'::jsonb,'attempts','{}'::jsonb,'resume_request_id',j->>'request_id',
  'previous_windows',COALESCE(p.recovery_state->'previous_windows','[]')||jsonb_build_array(
   (p.recovery_state-'previous_windows')||jsonb_build_object('retry_cost','platform')));
 UPDATE public.ecom_image_plans SET status='planning',lease_token=NULL,lease_expires_at=NULL,recovery_state=state,
  execution_guard=CASE WHEN (j->>'attempts')::int=5 THEN
    p.execution_guard||jsonb_build_object('final_window',j->>'request_id') ELSE p.execution_guard END,
  updated_at=NOW() WHERE id=p.id;
 UPDATE public.detail_projects SET status='analyzing',updated_at=NOW() WHERE id=p.project_id;
 RETURN jsonb_build_object('status','resumed');
END $$;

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
   AND p.generation_run_id::text=d.run_state->>'run_id' AND (
      (p.status='planning' AND (p.execution_guard->>'state' IS DISTINCT FROM 'terminated'
                                OR p.lease_expires_at>clock_timestamp()))
      OR public.detail_unresolved(p.recovery_state)))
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

CREATE FUNCTION public.control_detail_execution(
 p_project_id UUID,p_plan_id UUID,p_run_id UUID,p_action TEXT,p_request_id UUID,p_expected_epoch BIGINT)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; g JSONB; prior public.detail_execution_controls%ROWTYPE;
 s TEXT; jobs JSONB;
BEGIN
 p=public.lock_ecom_format_plan(p_plan_id);
 IF p.project_id IS DISTINCT FROM p_project_id OR p.generation_run_id IS DISTINCT FROM p_run_id THEN
  RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 g=p.execution_guard;
 SELECT * INTO prior FROM public.detail_execution_controls WHERE plan_id=p_plan_id AND request_id=p_request_id;
 IF FOUND THEN
  IF prior.action IS DISTINCT FROM p_action OR prior.expected_epoch IS DISTINCT FROM p_expected_epoch THEN
   RAISE EXCEPTION 'DETAIL_CONTROL_CONFLICT' USING ERRCODE='55000'; END IF;
  RETURN prior.result;
 END IF;
 IF p_request_id IS NULL OR p_action IS NULL OR p_action NOT IN ('pause','terminate','resume')
   OR p_expected_epoch IS DISTINCT FROM COALESCE((g->>'epoch')::bigint,0) THEN
  RAISE EXCEPTION 'DETAIL_CONTROL_CONFLICT' USING ERRCODE='55000'; END IF;
 s=COALESCE(g->>'state','active');
 IF s='terminated' OR (p_action='resume' AND s NOT IN ('manual','paused'))
   OR (p_action='pause' AND s='paused') THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 g=g||jsonb_build_object('epoch',p_expected_epoch+1);
 -- Fence delivery claims that have not committed an order. Preserve their stable request IDs.
 SELECT COALESCE(jsonb_object_agg(key,CASE WHEN value->>'status'='running'
   THEN (value-'claim_token'-'lease_expires_at')||jsonb_build_object('status','waiting','next_retry_at',NOW())
   ELSE value END),'{}'::jsonb) INTO jobs FROM jsonb_each(p.delivery_recovery);
 IF p_action='resume' THEN
  IF public.detail_unresolved(p.recovery_state) THEN
   RAISE EXCEPTION 'ECOM_PLAN_EXECUTION_UNCERTAIN' USING ERRCODE='55000'; END IF;
  IF p.status NOT IN ('planning','failed','ready') THEN
   RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
  g=(g-'manual_lease'-'reason')||jsonb_build_object('state','active','manual_grant',p_request_id,
    'manual_count',COALESCE((g->>'manual_count')::int,0)+1,'manual_deadline',clock_timestamp()+interval '60 minutes');
 ELSE
  g=g||jsonb_build_object('state',CASE WHEN p_action='pause' THEN 'paused' ELSE 'terminated' END,
    'reason',CASE WHEN p_action='pause' THEN 'DETAIL_PAUSED' ELSE 'DETAIL_TERMINATED' END);
 END IF;
 UPDATE public.ecom_image_plans SET execution_guard=g,delivery_recovery=jobs,
    lease_token=CASE WHEN p_action='resume' THEN NULL ELSE lease_token END,
    lease_expires_at=CASE WHEN p_action='resume' THEN NULL ELSE lease_expires_at END,
    row_version=row_version+1,updated_at=NOW() WHERE id=p.id;
 IF p_action='resume' AND p.status='planning' AND p.recovery_state ? 'window_task_id' THEN
  -- Pauses can outlast the old wall clock. Preserve all evidence; exactly one
  -- explicitly granted claim may start a fresh clock after the unknown check.
  UPDATE public.ecom_image_plans SET recovery_state=jsonb_build_object('version',1,
    'window_task_id',p_request_id,'pending_start',true,'counts','{}'::jsonb,'attempts','{}'::jsonb,
    'resume_request_id',p_request_id,'previous_windows',COALESCE(p.recovery_state->'previous_windows','[]')||
       jsonb_build_array(p.recovery_state-'previous_windows')) WHERE id=p.id;
 ELSIF p_action='resume' AND (p.status='failed' OR (p.status='ready' AND p.recovery_state ? 'acceptance_error')) THEN
  PERFORM public.resume_detail_page_plan(p.project_id,p.id,p_request_id);
 END IF;
 IF p_action='resume' THEN
  UPDATE public.detail_projects SET status='analyzing',updated_at=NOW()
   WHERE id=p.project_id AND status='failed' AND run_state->>'run_id'=p_run_id::text;
 END IF;
 INSERT INTO public.detail_execution_controls(plan_id,run_id,actor_id,org_id,request_id,action,expected_epoch,result)
 VALUES(p.id,p.generation_run_id,p.user_id,p.org_id,p_request_id,p_action,p_expected_epoch,g);
 RETURN g;
END $$;
REVOKE ALL ON FUNCTION public.control_detail_execution(UUID,UUID,UUID,TEXT,UUID,BIGINT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.control_detail_execution(UUID,UUID,UUID,TEXT,UUID,BIGINT) TO everydayai;
RESET ROLE;

-- Runs after guard_detail_image_source has authenticated and locked the project.
-- Only detail image inserts reach this trigger. Replays returning prior task IDs
-- and receipt UPDATEs do not acquire any new external execution right.
SET LOCAL ROLE everydayai;
CREATE FUNCTION public.guard_detail_new_order()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE o JSONB:=NEW.request_params#>'{_media_request_v1,origin}'; g JSONB; j JSONB; a JSONB;
BEGIN
 SELECT execution_guard,acceptance_guard,delivery_recovery->('image:'||(o#>>'{plan_source,item_id}')) INTO g,a,j
 FROM public.ecom_image_plans WHERE id=(o#>>'{plan_source,plan_id}')::uuid AND source_kind='detail_project'
  AND generation_run_id=(o->>'generation_run_id')::uuid FOR UPDATE;
 IF NOT FOUND OR COALESCE(g->>'state','active')<>'active'
   OR (NOT (o ? 'retry_request_id') AND a<>'{}' AND (
      a->>'status' IS DISTINCT FROM 'running' OR a->>'epoch' IS DISTINCT FROM COALESCE(g->>'epoch','0')
      OR a->>'token' IS DISTINCT FROM current_setting('app.detail_acceptance_token',true)
      OR (a->>'lease_expires_at')::timestamptz<=clock_timestamp()))
   OR (o ? 'delivery_retry_token' AND (j->>'epoch' IS DISTINCT FROM COALESCE(g->>'epoch','0')
      OR (j->>'lease_expires_at')::timestamptz<=clock_timestamp())) THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.guard_detail_new_order() FROM PUBLIC;
CREATE TRIGGER guard_detail_new_order BEFORE INSERT ON public.tasks FOR EACH ROW
 WHEN (NEW.request_params#>>'{_media_request_v1,origin,destination}'='detail_project')
 EXECUTE FUNCTION public.guard_detail_new_order();
RESET ROLE;

-- Reserve before reference verification. A lost worker spends its opportunity,
-- including when no exception handler can run. Never replace a submitted group.
SET LOCAL ROLE everydayai_owner;
CREATE FUNCTION public.claim_detail_acceptance(p_plan_id UUID,p_token UUID,p_expected_epoch BIGINT)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; a JSONB; g JSONB; n INT; cutoff TIMESTAMPTZ; reason TEXT;
BEGIN
 p=public.lock_ecom_format_plan(p_plan_id);
 a=p.acceptance_guard; g=p.execution_guard;
 IF p_token IS NULL OR p.status<>'ready' OR p.recovery_state ? 'acceptance_error'
    OR COALESCE(g->>'state','active')<>'active'
    OR COALESCE((g->>'epoch')::bigint,0) IS DISTINCT FROM p_expected_epoch THEN
  RETURN jsonb_build_object('outcome','blocked');
 END IF;
 IF a->>'status'='submitted' OR NOT EXISTS(
     SELECT 1 FROM jsonb_array_elements(p.items) i WHERE NOT EXISTS(
       SELECT 1 FROM public.tasks t WHERE t.user_id=p.user_id AND t.org_id IS NOT DISTINCT FROM p.org_id
        AND t.request_params#>>'{_media_request_v1,origin,plan_source,plan_id}'=p.id::text
        AND t.request_params#>>'{_media_request_v1,origin,plan_source,item_id}'=i.value->>'item_id')) THEN
  RETURN jsonb_build_object('outcome','replay');
 END IF;
 IF a->>'epoch'=p_expected_epoch::text AND a->>'status'='running'
    AND (a->>'lease_expires_at')::timestamptz>clock_timestamp() THEN
  RETURN jsonb_build_object('outcome','waiting');
 END IF;
 n=COALESCE((a->>'attempts')::int,(p.delivery_recovery#>>'{acceptance,attempts}')::int,0);
 cutoff=COALESCE((g->>'manual_deadline')::timestamptz,(a->>'deadline')::timestamptz,
   (p.delivery_recovery#>>'{acceptance,deadline}')::timestamptz,
   CASE WHEN n>0 THEN p.created_at ELSE clock_timestamp() END+interval '60 minutes');
 IF cutoff<=clock_timestamp() THEN reason='DETAIL_RETRY_DEADLINE';
 ELSIF g ? 'manual_grant' THEN
  IF a->>'epoch'=p_expected_epoch::text THEN reason='DETAIL_RETRY_LIMIT'; END IF;
 ELSIF n>=3 THEN reason='DETAIL_NO_PROGRESS';
 END IF;
 IF reason IS NOT NULL THEN
  UPDATE public.ecom_image_plans SET execution_guard=g||jsonb_build_object('state','manual',
   'epoch',p_expected_epoch+1,'reason',reason) WHERE id=p.id;
  RETURN jsonb_build_object('outcome','blocked','reason',reason);
 END IF;
 IF a->>'token'=p_token::text THEN RETURN jsonb_build_object('outcome','blocked'); END IF;
 a=jsonb_build_object('token',p_token,'epoch',p_expected_epoch,'status','running',
    'attempts',n+1,'deadline',cutoff,'lease_expires_at',LEAST(cutoff,clock_timestamp()+interval '120 seconds'));
 UPDATE public.ecom_image_plans SET acceptance_guard=a WHERE id=p.id;
 RETURN jsonb_build_object('outcome','execute','attempts',n+1);
END $$;

CREATE FUNCTION public.detail_acceptance_live(p public.ecom_image_plans,p_token UUID)
RETURNS BOOLEAN LANGUAGE sql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT COALESCE(p_token IS NOT NULL AND p.status='ready'
  AND COALESCE(p.execution_guard->>'state','active')='active'
  AND p.acceptance_guard->>'status'='running'
  AND p.acceptance_guard->>'token'=p_token::text
  AND p.acceptance_guard->>'epoch'=COALESCE(p.execution_guard->>'epoch','0')
  AND (p.acceptance_guard->>'lease_expires_at')::timestamptz>clock_timestamp(),false)
$$;

CREATE FUNCTION public.finish_detail_acceptance_error(p_plan_id UUID,p_token UUID,p_error JSONB)
RETURNS BOOLEAN LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE;
BEGIN
 p=public.lock_ecom_format_plan(p_plan_id);
 IF NOT public.detail_acceptance_live(p,p_token) OR (p_error->>'code' ~ '^[A-Z0-9_]{1,128}$') IS NOT TRUE
   OR NULLIF(p_error->>'attempt_id','') IS NULL THEN RETURN false; END IF;
 UPDATE public.ecom_image_plans SET acceptance_guard=acceptance_guard||'{"status":"failed"}'::jsonb,
  recovery_state=recovery_state||jsonb_build_object('acceptance_error',p_error) WHERE id=p.id;
 RETURN true;
END $$;

CREATE FUNCTION public.accept_claimed_detail_group(
 p_project_id UUID,p_plan_id UUID,p_snapshots JSONB,p_org_id UUID,p_token UUID)
RETURNS JSONB LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE p public.ecom_image_plans%ROWTYPE; receipts JSONB;
BEGIN
 p=public.lock_ecom_format_plan(p_plan_id);
 IF p.project_id IS DISTINCT FROM p_project_id OR p.org_id IS DISTINCT FROM p_org_id
    OR NOT public.detail_acceptance_live(p,p_token) THEN
  RAISE EXCEPTION 'DETAIL_EXECUTION_BLOCKED' USING ERRCODE='55000'; END IF;
 IF jsonb_array_length(p_snapshots) IS DISTINCT FROM jsonb_array_length(p.items)
    OR EXISTS(SELECT i.value->>'item_id' FROM jsonb_array_elements(p.items) i
              EXCEPT SELECT x.value->>'item_id' FROM jsonb_array_elements(p_snapshots) x)
    OR EXISTS(SELECT 1 FROM jsonb_array_elements(p_snapshots) x
              WHERE (x.value#>'{snapshot,origin}') ? 'retry_request_id') THEN
  RAISE EXCEPTION 'DETAIL_GROUP_INVALID' USING ERRCODE='22023'; END IF;
 PERFORM set_config('app.detail_acceptance_token',p_token::text,true);
 receipts=public.accept_detail_page_group(p_project_id,p_plan_id,p_snapshots,p_org_id);
 PERFORM set_config('app.detail_acceptance_token','',true);
 UPDATE public.ecom_image_plans SET acceptance_guard=acceptance_guard||'{"status":"submitted"}'::jsonb WHERE id=p.id;
 RETURN receipts;
END $$;
REVOKE ALL ON FUNCTION public.claim_detail_acceptance(UUID,UUID,BIGINT),
 public.detail_acceptance_live(public.ecom_image_plans,UUID),
 public.finish_detail_acceptance_error(UUID,UUID,JSONB),
 public.accept_claimed_detail_group(UUID,UUID,JSONB,UUID,UUID) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.claim_detail_acceptance(UUID,UUID,BIGINT),
 public.detail_acceptance_live(public.ecom_image_plans,UUID),
 public.finish_detail_acceptance_error(UUID,UUID,JSONB),
 public.accept_claimed_detail_group(UUID,UUID,JSONB,UUID,UUID) TO everydayai;
RESET ROLE;
