-- A small replaceable read model. Original audit order and credit inputs stay intact.
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.ecom_image_plans ADD COLUMN detail_runtime_summary JSONB;

CREATE FUNCTION public.detail_plan_projection(s JSONB, stages JSONB)
RETURNS JSONB LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT jsonb_strip_nulls(jsonb_build_object(
    'attempt_count',jsonb_array_length(stages),
    'window_task_id',s->'window_task_id','resume_request_id',s->'resume_request_id',
    'deadline',s->'deadline','last_error',s->'last_error','acceptance_error',s->'acceptance_error',
    'safety_blocked',bool_or(a.value#>>'{usage,finish_reason}' IN ('content_filter','safety','SAFETY')),
    'unresolved',public.detail_unresolved(s)))
 FROM jsonb_each(s->'attempts') a
$$;
REVOKE ALL ON FUNCTION public.detail_plan_projection(JSONB,JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.detail_plan_projection(JSONB,JSONB) TO everydayai;

CREATE FUNCTION public.refresh_detail_runtime_summary()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
 NEW.detail_runtime_summary=public.detail_plan_projection(NEW.recovery_state,NEW.stage_attempts);
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.refresh_detail_runtime_summary() FROM PUBLIC;
CREATE TRIGGER detail_update_runtime_summary BEFORE INSERT OR UPDATE OF
 recovery_state,stage_attempts,detail_runtime_summary,source_kind ON public.ecom_image_plans
 FOR EACH ROW WHEN (NEW.source_kind='detail_project') EXECUTE FUNCTION public.refresh_detail_runtime_summary();

-- No bulk rewrite during migration. A nullable projection also keeps old rows readable.
-- One-based ordinals refer to the original append-only arrays. Never return raw
-- model payloads, internal IDs, signed media URLs or diagnostics in this RPC.
CREATE FUNCTION public.read_detail_plan_history(p_project_id UUID,p_plan_id UUID,p_kind TEXT,
 p_before INTEGER DEFAULT NULL,p_limit INTEGER DEFAULT 30)
RETURNS JSONB LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE history JSONB; n INTEGER; top_index INTEGER; start_index INTEGER; page JSONB;
BEGIN
 IF SESSION_USER<>'everydayai' OR current_setting('app.access_kind',TRUE) IS DISTINCT FROM 'runtime' THEN
  RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 IF p_kind IS NULL OR p_kind NOT IN ('stages','windows') OR p_limit IS NULL
  OR p_limit NOT BETWEEN 1 AND 100 OR p_before<1 THEN
  RAISE EXCEPTION 'DETAIL_HISTORY_INVALID' USING ERRCODE='22023'; END IF;
 SELECT CASE WHEN p_kind='stages' THEN p.stage_attempts
        ELSE COALESCE(p.recovery_state->'previous_windows','[]'::jsonb) END INTO history
 FROM public.ecom_image_plans p JOIN public.detail_projects d ON d.id=p.project_id
 WHERE d.id=p_project_id AND d.status<>'archived' AND p.id=p_plan_id AND p.source_kind='detail_project'
   AND d.user_id=NULLIF(current_setting('app.actor_user_id',TRUE),'')::uuid AND p.user_id=d.user_id
   AND d.org_id IS NOT DISTINCT FROM NULLIF(current_setting('app.org_id',TRUE),'')::uuid
   AND p.org_id IS NOT DISTINCT FROM d.org_id;
 IF NOT FOUND THEN RAISE EXCEPTION 'DETAIL_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 n=jsonb_array_length(history);
 top_index=LEAST(n,p_before-1);
 start_index=GREATEST(1,top_index-p_limit+1);
 -- Slice once before reading individual fields; otherwise each operator may
 -- decompress the original toasted array separately for every displayed row.
 IF top_index>=start_index THEN
  history=jsonb_path_query_array(history,format('$[%s to %s]',start_index-1,top_index-1)::jsonpath);
 END IF;
 SELECT jsonb_agg(CASE WHEN p_kind='stages' THEN jsonb_build_object('ordinal',i,
     'stage',CASE WHEN v->>'stage' IN ('1','2','3') THEN (v->>'stage')::int END,
     'status',CASE WHEN v->>'status' ~ '^[a-z_]{1,40}$' THEN v->>'status' END,
     'code',CASE WHEN v#>>'{error,code}' ~ '^[A-Z0-9_]{1,128}$' THEN v#>>'{error,code}' END)
   ELSE jsonb_build_object('ordinal',i,
     'deadline',CASE WHEN v->>'deadline' ~ '^[0-9TZ:.+ -]{10,40}$' THEN v->>'deadline' END,
     'attempt_count',(SELECT count(*) FROM jsonb_object_keys(v->'attempts')))
   END ORDER BY i DESC) INTO page
 FROM generate_series(start_index,top_index) i CROSS JOIN LATERAL (SELECT history->(i-start_index) AS v) x;
 RETURN jsonb_build_object('items',COALESCE(page,'[]'::jsonb),
    'total',n,'next_before',CASE WHEN start_index>1 THEN start_index END);
END $$;
REVOKE ALL ON FUNCTION public.read_detail_plan_history(UUID,UUID,TEXT,INTEGER,INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.read_detail_plan_history(UUID,UUID,TEXT,INTEGER,INTEGER) TO everydayai;
RESET ROLE;
