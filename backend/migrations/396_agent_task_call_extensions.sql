-- Validate native text records and independent image recipes in the same
-- state transition. Keep the existing slot, actor and lease checks.
SET LOCAL ROLE everydayai;

CREATE FUNCTION public.agent_task_call_shape(p_state jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE saves jsonb; requirements jsonb; a jsonb; b jsonb; body jsonb; src jsonb;
BEGIN
 IF jsonb_typeof(p_state->'call_bindings') IS DISTINCT FROM 'array'
    OR jsonb_typeof(p_state->'artifacts') IS DISTINCT FROM 'array'
    OR jsonb_typeof(p_state->'steps') IS DISTINCT FROM 'array'
    OR jsonb_typeof(p_state->'requirements') IS DISTINCT FROM 'array'
    OR jsonb_typeof(p_state->'results') IS DISTINCT FROM 'array' THEN RETURN NULL; END IF;
 SELECT COALESCE(jsonb_agg(value->>'step_id'),'[]') INTO saves
 FROM jsonb_array_elements(p_state->'call_bindings') WHERE value->>'tool_name'='save_task_text';
 -- A partial result refers to a real step and its own artifacts. Other
 -- independent steps need not be finished yet.
 IF EXISTS (SELECT FROM jsonb_array_elements(p_state->'results') r
       WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(p_state->'steps') s
         WHERE s->>'id'=r->>'step_id' AND NOT EXISTS (
           SELECT FROM jsonb_array_elements_text(s->'depends_on') d(id)
           WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(p_state->'results') done
                              WHERE done->>'step_id'=d.id)))
       OR COALESCE(jsonb_array_length(r->'artifact_ids'),0)=0
       OR EXISTS (SELECT FROM jsonb_array_elements_text(r->'artifact_ids') k(id)
            WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(p_state->'artifacts') art
                             WHERE art->>'id'=k.id AND art->>'step_id'=r->>'step_id')))
 THEN RETURN NULL; END IF;
 IF EXISTS (SELECT FROM jsonb_array_elements(p_state->'steps') s
            WHERE (saves ? (s->>'id')) IS DISTINCT FROM (s->>'capability'='task.text.save'))
    OR EXISTS (SELECT FROM jsonb_array_elements(p_state->'requirements') r
               WHERE saves ? replace(r->>'id','host.result.','host.call.')
                 AND r->>'artifact_kind' IS DISTINCT FROM 'text')
    OR EXISTS (SELECT FROM jsonb_array_elements(p_state->'call_bindings') c
               WHERE c->>'tool_name'='save_task_text' AND (
                 (SELECT count(*) FROM jsonb_array_elements(p_state->'artifacts') x
                   WHERE x->>'step_id'=c->>'step_id' AND x->>'source_call_id'=c->>'call_id')<>1
                 OR (SELECT count(*) FROM jsonb_array_elements(p_state->'results') x
                   WHERE x->>'step_id'=c->>'step_id')<>1))
    OR EXISTS (SELECT FROM jsonb_array_elements(p_state->'artifacts') x
               GROUP BY x->>'id' HAVING count(*)>1) THEN RETURN NULL; END IF;

 FOR a IN SELECT value FROM jsonb_array_elements(p_state->'artifacts')
          WHERE saves ? (value->>'step_id') OR value->'validations' ? 'image.direct.recipe'
 LOOP
   SELECT value INTO b FROM jsonb_array_elements(p_state->'call_bindings')
      WHERE value->>'step_id'=a->>'step_id' AND value->>'call_id'=a->>'source_call_id';
   IF b IS NULL OR a->>'kind' IS DISTINCT FROM 'text' OR NULLIF(a->>'id','') IS NULL
      OR NULLIF(a->>'source_task_id','') IS NULL
      OR a->>'source_task_id' IS DISTINCT FROM a->>'delivery_task_id'
      OR NULLIF(a->>'inline_text','') IS NULL
      OR a->>'sha256' IS DISTINCT FROM encode(sha256(convert_to(a->>'inline_text','UTF8')),'hex')
      OR NOT COALESCE(a->'validations' @> '["artifact.exists"]',false) THEN RETURN NULL; END IF;
   body := (a->>'inline_text')::jsonb;
   IF b->>'tool_name'='save_task_text' THEN
     IF a->>'reference' IS DISTINCT FROM ('task-text:' || (p_state->>'root_task_id') || ':' || (a->>'id'))
        OR COALESCE(body->>'version','') NOT IN ('2','3')
        OR NOT COALESCE(a->'validations' ? ('content.object.v'||(body->>'version')),false)
        OR a->'validations' ? 'image.direct.recipe'
        OR (SELECT count(*) FROM jsonb_array_elements(p_state->'results') r
            WHERE r->>'step_id'=a->>'step_id' AND r->'artifact_ids'=jsonb_build_array(a->>'id')
              AND r->>'completed_task_id'=a->>'delivery_task_id')<>1 THEN RETURN NULL; END IF;
   ELSE
     IF b->>'tool_name' IS DISTINCT FROM 'generate_image'
        OR a->>'reference' IS DISTINCT FROM ('image-input:'||(b->>'call_id'))
        OR a->>'id' IS DISTINCT FROM ('direct-recipe-'||left(encode(sha256(convert_to(to_jsonb(b->>'step_id')::text,'UTF8')),'hex'),32))
        OR body->'material_binding_version' IS DISTINCT FROM '1'::jsonb
        OR body->>'arguments_sha256' IS DISTINCT FROM b->>'arguments_sha256'
        OR jsonb_typeof(body->'normalized') IS DISTINCT FROM 'object'
        OR jsonb_typeof(body->'resolved') IS DISTINCT FROM 'array' THEN RETURN NULL; END IF;
     src := body#>'{normalized,source_prompt,content_object,source}';
     IF (body#>'{normalized,source_prompt}') ? 'content_object' AND src IS NULL THEN RETURN NULL; END IF;
     IF src IS NOT NULL AND NOT EXISTS (
         SELECT FROM jsonb_array_elements(p_state->'artifacts') x
         WHERE x->>'id'=src->>'artifact_id' AND x->>'sha256'=src->>'sha256'
           AND x->'validations' ?| ARRAY['content.object.v2','content.object.v3']
           AND (src->>'item_index')::int BETWEEN 1 AND jsonb_array_length((x->>'inline_text')::jsonb#>'{document,items}'))
     THEN RETURN NULL; END IF;
   END IF;
 END LOOP;
 -- 371 recognises non-image results as receipts. Check text first and
 -- normalize only its requirement kind for that structural validator.
 IF saves='[]'::jsonb THEN RETURN p_state; END IF;
 SELECT jsonb_agg(CASE WHEN saves ? replace(r->>'id','host.result.','host.call.')
          THEN jsonb_set(r,'{artifact_kind}','"receipt"') ELSE r END ORDER BY n)
   INTO requirements FROM jsonb_array_elements(p_state->'requirements') WITH ORDINALITY q(r,n);
 RETURN jsonb_set(p_state,'{requirements}',requirements);
EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range OR invalid_parameter_value THEN RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.agent_task_call_shape(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.agent_task_call_shape(jsonb) TO everydayai,everydayai_owner;

-- Preserve the live slot validation and privileges installed by 381/390.
DO $migration$
DECLARE definition text := pg_get_functiondef('public.agent_task_direct_records_valid(jsonb)'::regprocedure);
BEGIN
 IF strpos(definition,'public.agent_task_content_record_projection(')=0 THEN RAISE EXCEPTION 'unexpected direct record contract'; END IF;
 EXECUTE replace(definition,'public.agent_task_content_record_projection(','public.agent_task_call_shape(');
END $migration$;

CREATE OR REPLACE FUNCTION public.agent_task_direct_extension_valid(p_old jsonb,p_new jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE key text; a jsonb; r jsonb;
BEGIN
 IF p_old->'model_directed' IS DISTINCT FROM 'true'::jsonb OR p_old->>'status' IS DISTINCT FROM 'active'
    OR public.agent_task_direct_records_valid(p_new) IS NOT TRUE
    OR (p_old-ARRAY['revision','requirements','steps','call_bindings','working_plan','artifacts','results'])
       IS DISTINCT FROM (p_new-ARRAY['revision','requirements','steps','call_bindings','working_plan','artifacts','results'])
 THEN RETURN false; END IF;
 FOREACH key IN ARRAY ARRAY['requirements','steps','call_bindings','artifacts','results'] LOOP
    IF public.agent_task_json_array_prefix(p_old->key,p_new->key) IS NOT TRUE THEN RETURN false; END IF;
 END LOOP;
 IF EXISTS (SELECT FROM jsonb_array_elements(p_new->'call_bindings') x
            WHERE x->>'tool_name'='save_task_image_plan' AND NOT p_old->'call_bindings' @> jsonb_build_array(x))
 THEN RETURN public.agent_task_direct_extension_valid_before377(p_old,p_new); END IF;
 FOR a IN SELECT value FROM jsonb_array_elements(p_new->'artifacts')
          OFFSET jsonb_array_length(p_old->'artifacts') LOOP
   IF NOT EXISTS (SELECT FROM jsonb_array_elements(p_new->'call_bindings') x
       WHERE x->>'call_id'=a->>'source_call_id' AND x->>'step_id'=a->>'step_id'
         AND ((x->>'tool_name'='save_task_text' AND NOT p_old->'call_bindings' @> jsonb_build_array(x)) OR
              (x->>'tool_name'='generate_image' AND a->'validations' ? 'image.direct.recipe')))
   THEN RETURN false; END IF;
 END LOOP;
 FOR r IN SELECT value FROM jsonb_array_elements(p_new->'results')
          OFFSET jsonb_array_length(p_old->'results') LOOP
   IF NOT EXISTS (SELECT FROM jsonb_array_elements(p_new->'call_bindings') x
       WHERE x->>'step_id'=r->>'step_id' AND x->>'tool_name'='save_task_text'
         AND NOT p_old->'call_bindings' @> jsonb_build_array(x))
   THEN RETURN false; END IF;
 END LOOP;
 RETURN true;
END $$;

-- Mirror the checkpoint RPC's ownership fence on direct state writes.
CREATE FUNCTION public.guard_agent_call_evidence() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE prior jsonb; task jsonb; marker jsonb; k text; owner_key text;
BEGIN
 IF TG_TABLE_NAME='agent_task_states' THEN
   IF NEW.state->'model_directed' IS DISTINCT FROM 'true'::jsonb THEN RETURN NEW; END IF;
   prior:=CASE WHEN TG_OP='UPDATE' THEN OLD.state ELSE '{}'::jsonb END;
   FOREACH k IN ARRAY ARRAY['artifacts','results'] LOOP
     IF prior->k IS NOT DISTINCT FROM NEW.state->k THEN CONTINUE; END IF;
     owner_key:=CASE WHEN k='artifacts' THEN 'delivery_task_id' ELSE 'completed_task_id' END;
     IF EXISTS (SELECT FROM jsonb_array_elements(prior->k) x
                  WHERE NOT EXISTS (SELECT FROM jsonb_array_elements(NEW.state->k) y WHERE y=x))
        OR EXISTS (SELECT FROM jsonb_array_elements(NEW.state->k) y
                  WHERE y->>owner_key IS DISTINCT FROM NEW.owner_task_id::text
                    AND NOT EXISTS (SELECT FROM jsonb_array_elements(prior->k) x WHERE x=y))
     THEN RAISE EXCEPTION 'TASK_ARTIFACT_DELIVERY_IMMUTABLE' USING ERRCODE='42501'; END IF;
   END LOOP;
 ELSE
   marker:=NEW.state->'_inline_media_action';
   IF marker IS NULL THEN RETURN NEW; END IF;
   task:=NEW.state->'_task_execution';
   IF marker->>'owner_task_id' IS DISTINCT FROM NEW.task_id::text
      OR marker->>'turn_id' IS DISTINCT FROM NEW.turn_id::text
      OR marker->>'save_id' IS DISTINCT FROM 'inline-save-' || left(encode(sha256(convert_to(
          '[' || to_json(marker->>'turn_id')::text || ',' || to_json(marker->>'call_id')::text || ']', 'UTF8')), 'hex'),32)
      OR 1 <> (SELECT count(*) FROM jsonb_array_elements(task->'call_bindings') b
        JOIN jsonb_array_elements(task->'artifacts') a ON a->>'step_id'=b->>'step_id'
          AND a->>'source_call_id'=b->>'call_id'
        WHERE b->>'tool_name'='generate_image' AND b->>'call_id'=marker->>'call_id'
          AND b->>'arguments_sha256'=marker->>'native_sha256'
          AND a->'validations' ? 'image.direct.recipe'
          AND jsonb_strip_nulls(marker->'reference') =
              (a->>'inline_text')::jsonb#>'{normalized,source_prompt,content_object,source}'
          AND EXISTS (SELECT FROM jsonb_array_elements(task->'artifacts') x
            JOIN jsonb_array_elements(task->'call_bindings') save ON save->>'step_id'=x->>'step_id'
              AND save->>'call_id'=x->>'source_call_id'
            WHERE save->>'tool_name'='save_task_text' AND save->>'call_id'=marker->>'save_id'
              AND x->>'id'=marker#>>'{reference,artifact_id}' AND x->>'sha256'=marker#>>'{reference,sha256}'
              AND x->>'delivery_task_id'=NEW.task_id::text
              AND x->'validations' ?| ARRAY['content.object.v2','content.object.v3']
              AND (marker#>>'{reference,item_index}')::int BETWEEN 1 AND
                  jsonb_array_length((x->>'inline_text')::jsonb#>'{document,items}')))
   THEN RAISE EXCEPTION 'TASK_IMAGE_PREPARATION_INVALID' USING ERRCODE='22023'; END IF;
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.guard_agent_call_evidence() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.guard_agent_call_evidence() TO everydayai_owner;
CREATE TRIGGER task_evidence_guard AFTER INSERT OR UPDATE OF state ON public.agent_task_states
 FOR EACH ROW EXECUTE FUNCTION public.guard_agent_call_evidence();
DO $$ DECLARE v_owner text; BEGIN
    SELECT pg_get_userbyid(relowner) INTO v_owner FROM pg_class
     WHERE oid='public.conversation_turn_checkpoints'::regclass;
    IF v_owner NOT IN ('everydayai','everydayai_owner') THEN
        RAISE EXCEPTION 'TASK_EXECUTION_CHECKPOINT_OWNER_UNSUPPORTED';
    END IF;
    EXECUTE format('SET LOCAL ROLE %I',v_owner);
END $$;

CREATE TRIGGER task_image_evidence_guard BEFORE INSERT OR UPDATE OF state ON public.conversation_turn_checkpoints
 FOR EACH ROW EXECUTE FUNCTION public.guard_agent_call_evidence();
RESET ROLE;
