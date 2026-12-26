-- Restore the pre-395 execution contract in the migration runner's transaction.
-- No task, billing, invocation or order data is rewritten. Keep 395/396 history.
SET LOCAL lock_timeout = '5s';
DO $verify$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='public.conversation_turn_checkpoints'::regclass
     AND tgname='task_image_evidence_guard' AND tgenabled='O' AND tgfoid='public.guard_agent_call_evidence()'::regprocedure)
 OR NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='public.agent_task_states'::regclass
     AND tgname='task_evidence_guard' AND tgenabled='O' AND tgfoid='public.guard_agent_call_evidence()'::regprocedure)
 THEN RAISE EXCEPTION 'Unexpected task evidence guards'; END IF;
END $verify$;
DO $$ DECLARE v_owner text; BEGIN
    SELECT pg_get_userbyid(relowner) INTO v_owner FROM pg_class
     WHERE oid='public.conversation_turn_checkpoints'::regclass;
    IF v_owner NOT IN ('everydayai','everydayai_owner') THEN
        RAISE EXCEPTION 'TASK_EXECUTION_CHECKPOINT_OWNER_UNSUPPORTED';
    END IF;
    EXECUTE format('SET LOCAL ROLE %I',v_owner);
END $$;
DROP TRIGGER task_image_evidence_guard ON public.conversation_turn_checkpoints;
SET LOCAL ROLE everydayai;
DROP TRIGGER task_evidence_guard ON public.agent_task_states;
DROP FUNCTION public.guard_agent_call_evidence();
-- Stop new mixed submissions first. No stored record is rewritten.
SET LOCAL ROLE everydayai;
DO $migration$
DECLARE definition text := pg_get_functiondef('public.agent_task_direct_records_valid(jsonb)'::regprocedure);
BEGIN
 IF strpos(definition,'public.agent_task_call_shape(')=0 THEN RAISE EXCEPTION 'unexpected direct record contract'; END IF;
 EXECUTE replace(definition,'public.agent_task_call_shape(','public.agent_task_content_record_projection(');
END $migration$;
CREATE OR REPLACE FUNCTION public.agent_task_direct_extension_valid(p_old jsonb,p_new jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT COALESCE(public.agent_task_direct_extension_valid_before377(
        public.agent_task_content_record_projection(p_old),public.agent_task_content_record_projection(p_new)),false)
$$;
DROP FUNCTION public.agent_task_call_shape(jsonb);
RESET ROLE;

-- Lock the actual proposal and user events. No conversation-wide target.
SET LOCAL ROLE everydayai;
DO $migration$
DECLARE
 adopt_sql text := pg_get_functiondef('public.adopt_agent_task_followup(uuid,uuid,uuid,bigint,text,jsonb,jsonb)'::regprocedure);
 items_sql text := pg_get_functiondef('public.agent_media_decision_items(jsonb,jsonb,text)'::regprocedure);
 catalog_sql text := pg_get_functiondef('public.read_agent_request_context(uuid,uuid)'::regprocedure);
 old_start text := $a$    OR p_payload->'_request_resolution_v1' IS DISTINCT FROM fresh->'_request_resolution_v1'
    OR p_payload->'_inline_media_action' IS DISTINCT FROM fresh->'_inline_media_action'
    OR p_payload->'_request_response_v1' IS DISTINCT FROM fresh->'_request_response_v1'
    OR fresh#>>'{_request_resolution_v1,status}' IS DISTINCT FROM 'resolved'
    OR fresh#>>'{_request_resolution_v1,input_message_id}' IS DISTINCT FROM t.input_message_id::text
    OR fresh#>>'{_request_resolution_v1,target,kind}' IS DISTINCT FROM 'content'
    OR fresh#>>'{_request_resolution_v1,target,root_task_id}' IS DISTINCT FROM p_root_task_id::text
    OR jsonb_typeof(fresh#>'{_request_resolution_v1,target,item_indices}') IS DISTINCT FROM 'array'
    OR jsonb_array_length(fresh#>'{_request_resolution_v1,target,item_indices}') NOT BETWEEN 1 AND 100
    OR NOT EXISTS(SELECT FROM jsonb_array_elements(s.state->'artifacts') a
        WHERE a->>'id'=fresh#>>'{_request_resolution_v1,target,artifact_id}'
          AND a->'validations' ?| ARRAY['content.object.v2','content.object.v3']
          AND (a->>'inline_text')::jsonb->'revision'=fresh#>'{_request_resolution_v1,target,revision}'
          AND EXISTS(SELECT FROM jsonb_array_elements(s.state->'results') r WHERE r->'artifact_ids' ? (a->>'id'))
          AND NOT EXISTS(SELECT FROM jsonb_array_elements(fresh#>'{_request_resolution_v1,target,item_indices}') i
              WHERE jsonb_typeof(i)<>'number' OR i::text !~ '^(100|[1-9][0-9]?)$'
                 OR i>to_jsonb(jsonb_array_length((a->>'inline_text')::jsonb#>'{document,items}')))
          AND NOT EXISTS(SELECT FROM jsonb_array_elements(s.state->'artifacts') newer
              WHERE newer->'validations' ?| ARRAY['content.object.v2','content.object.v3']
                AND (newer->>'inline_text')::jsonb->>'object_key'=(a->>'inline_text')::jsonb->>'object_key'
                AND ((newer->>'inline_text')::jsonb->>'revision')::integer>((a->>'inline_text')::jsonb->>'revision')::integer))
$a$;
 old_end text := $b$ ) THEN RAISE EXCEPTION 'REQUEST_TARGET_ADOPTION_MISMATCH'; END IF;$b$;
 old_event text := $c$AND NOT e ? 'attachments'$c$;
 guard_sql text := pg_get_functiondef('public.guard_agent_task_user_changes()'::regprocedure);
 old_guard text := ' IF oldbox IS NOT NULL AND (oldbox->>''root_task_id''';
 new_guard text := $guard$
 -- Only the queued adoption can prepend the authenticated root history.
 IF oldbox IS NOT NULL AND oldbox->>'root_task_id'=owner.id::text AND owner.id<>root
    AND owner.delivery_context->>'input_kind'='agent_task_followup'
    AND owner.delivery_context->>'logical_task_id'=root::text
    AND NEW.state#>'{_task_followup_input_checkpoint,_task_user_changes}'=oldbox
    AND NEW.state#>>'{_task_followup,source_root_task_id}'=root::text
    AND EXISTS (SELECT FROM public.agent_task_events ae WHERE ae.id::text=owner.delivery_context->>'event_id'
                AND ae.root_task_id=root AND ae.continuation_task_id=owner.id AND ae.status='queued')
    AND jsonb_array_length(box->'items')>=jsonb_array_length(oldbox->'items')
    AND NOT EXISTS (SELECT FROM jsonb_array_elements(oldbox->'items') WITH ORDINALITY o(entry,n)
      WHERE entry IS DISTINCT FROM box->'items'->((n-1)::int+jsonb_array_length(box->'items')-jsonb_array_length(oldbox->'items')))
 THEN
   oldbox:=box;
 END IF;
 IF oldbox IS NOT NULL AND (oldbox->>'root_task_id'$guard$;
 new_start text := $x$    OR p_payload->'_inline_media_action' IS DISTINCT FROM fresh->'_inline_media_action'
    OR p_payload->'_request_response_v1' IS DISTINCT FROM fresh->'_request_response_v1'
    OR fresh#>>'{_request_context_v1,input_message_id}' IS DISTINCT FROM t.input_message_id::text
    OR fresh#>'{_request_context_v1,catalog_version}' IS DISTINCT FROM '2'::jsonb
    OR fresh#>'{_request_context_v1,context_revision}' IS DISTINCT FROM to_jsonb(t.base_context_revision)
    OR (SELECT count(*) FROM jsonb_array_elements(fresh#>'{_request_context_v1,requests}') r
        WHERE r->>'message_id'=t.input_message_id::text)<>1
    OR NOT EXISTS (SELECT FROM jsonb_array_elements(fresh#>'{_request_context_v1,requests}') r
        JOIN public.messages m ON m.id=t.input_message_id
        WHERE r->>'message_id'=t.input_message_id::text AND r->>'task_id'=t.id::text
          AND r->>'source_sha256'=encode(sha256(convert_to(m.content::jsonb::text,'UTF8')),'hex'))
$x$;
 new_end text := $y$ ) THEN RAISE EXCEPTION 'REQUEST_CONTEXT_ADOPTION_MISMATCH'; END IF;
 DECLARE updates jsonb:=COALESCE(fresh#>'{_task_user_changes,items}','[]');
   cursor_ids jsonb:=COALESCE(fresh->'_task_direct_seen','[]');
 BEGIN
   IF fresh ? '_task_user_changes' THEN
     IF fresh#>>'{_task_user_changes,root_task_id}' IS DISTINCT FROM t.id::text
        OR p_payload->'_task_user_changes' IS DISTINCT FROM jsonb_build_object('version',1,'root_task_id',p_root_task_id,
           'items',COALESCE(cp#>'{_task_user_changes,items}','[]')||updates)
        OR p_payload->'_task_direct_seen' IS DISTINCT FROM (COALESCE(cp->'_task_direct_seen','[]')||cursor_ids)
        OR jsonb_array_length(cursor_ids)<>jsonb_array_length(updates)
        OR EXISTS(SELECT FROM jsonb_array_elements(updates) u WHERE u->>'owner_task_id' IS DISTINCT FROM t.id::text
           OR u->'delivered' IS DISTINCT FROM 'true'::jsonb OR NOT cursor_ids ? (u->>'event_id'))
       THEN RAISE EXCEPTION 'TASK_DIRECT_INPUT_CURSOR_INVALID'; END IF;
   ELSIF p_payload->'_task_user_changes' IS DISTINCT FROM cp->'_task_user_changes'
      OR p_payload->'_task_direct_seen' IS DISTINCT FROM cp->'_task_direct_seen' THEN
     RAISE EXCEPTION 'TASK_FOLLOWUP_CONTEXT_CHANGED';
   END IF;
   -- Check only the attempt bound to this locked execution and input.
   -- Historical receipts are evidence, not candidates for the current transfer.
   IF COALESCE(fresh#>'{_task_resume_attempt,references}','{}')='{}'::jsonb
      AND fresh ? '_request_context_v1'
      AND public.read_agent_content_followup(p_task_id,p_execution_token,NULL)#>'{source,multiple_roots}'='true'::jsonb
      THEN RAISE EXCEPTION 'TASK_FOLLOWUP_REFERENCE_REQUIRED'; END IF;
   IF fresh ? '_task_resume_attempt' THEN
     DECLARE attempt jsonb:=fresh->'_task_resume_attempt';
       active_id text:=attempt->>'call_id';
     BEGIN
       IF jsonb_typeof(attempt->'call_ids') IS DISTINCT FROM 'array'
          OR jsonb_array_length(attempt->'call_ids')=0
          OR (active_id IS NULL AND COALESCE(attempt->'references','{}')='{}')
          OR (active_id IS NOT NULL AND NOT (attempt->'call_ids' ? active_id))
          OR attempt->>'relation' IS DISTINCT FROM p_observation->>'relation'
          OR attempt->>'owner' IS DISTINCT FROM t.id::text
          OR attempt->>'root' IS DISTINCT FROM p_root_task_id::text
          OR attempt->>'source_sha256' IS DISTINCT FROM p_source_sha256
          OR COALESCE(attempt->>'calls_sha256','') !~ '^[0-9a-f]{64}$'
          -- Without a catalog the bootstrap binds the real input. Historic
          -- request adapters may also supply the message or revision slots.
          OR (NOT fresh ? '_request_context_v1' AND (
                fresh#>>'{_task_bootstrap,input,input_message_id}' IS DISTINCT FROM t.input_message_id::text
             OR fresh#>>'{_task_bootstrap,input,task_id}' IS DISTINCT FROM t.id::text))
          OR (NOT fresh ? '_request_context_v1' AND (
              COALESCE(attempt#>>'{anchor,0}','') NOT IN ('',t.input_message_id::text)
              OR COALESCE(attempt#>>'{anchor,1}','') NOT IN ('',COALESCE(t.base_context_revision::text,''))))
          OR attempt->>'input_revision' IS DISTINCT FROM encode(sha256(convert_to(replace(
              jsonb_build_array(t.id::text,
                CASE WHEN fresh ? '_request_context_v1' THEN t.input_message_id::text ELSE COALESCE(attempt#>>'{anchor,0}','') END,
                CASE WHEN fresh ? '_request_context_v1' THEN COALESCE(NULLIF(t.base_context_revision,0)::text,'') ELSE COALESCE(attempt#>>'{anchor,1}','') END,
                COALESCE((SELECT jsonb_agg(jsonb_build_array(v->>'event_id',v->>'message_sha256') ORDER BY i)
                  FROM jsonb_array_elements(updates) WITH ORDINALITY z(v,i)),'[]'::jsonb)
              )::text,', ',','),'UTF8')),'hex')
          OR NOT (
            WITH ids AS (
              SELECT id, ord FROM jsonb_array_elements_text(attempt->'call_ids') WITH ORDINALITY a(id,ord)
            ), declarations AS (
              SELECT m, wire->>'id' id, wire#>>'{function,name}' name, wire#>>'{function,arguments}' args
              FROM jsonb_array_elements(fresh->'messages') m
              CROSS JOIN LATERAL jsonb_array_elements(NULLIF(m->'tool_calls','null')) wire
              WHERE m->>'role'='assistant'
            ), receipts AS (
              SELECT m->>'tool_call_id' id, CASE WHEN (m->>'content') IS JSON OBJECT
                THEN (m->>'content')::jsonb END AS result
              FROM jsonb_array_elements(fresh->'messages') m WHERE m->>'role'='tool'
            ), actual AS (
              SELECT id, ord, m, args, result,
                     jsonb_build_object('id',id,'name',name,'arguments',args) entry,
                     COALESCE(args::jsonb->'base',args::jsonb->'content_source') ref
              FROM ids JOIN declarations USING(id) JOIN receipts USING(id)
            )
            SELECT (SELECT count(DISTINCT id) FROM ids)=jsonb_array_length(attempt->'call_ids')
              AND (SELECT count(*) FROM actual)=jsonb_array_length(attempt->'call_ids')
              AND (SELECT count(DISTINCT id) FROM actual)=jsonb_array_length(attempt->'call_ids')
              AND (SELECT count(DISTINCT m) FROM actual)=1
              AND NOT EXISTS (SELECT FROM actual WHERE COALESCE(id,'')='' OR
                CASE WHEN id=active_id THEN
                  (result @> '{"status":"resuming","ok":true}') IS NOT TRUE
                  OR args::jsonb->>'relation' IS DISTINCT FROM p_observation->>'relation'
                  OR result->>'calls_sha256' IS DISTINCT FROM attempt->>'calls_sha256'
                  OR result->>'input_revision' IS DISTINCT FROM attempt->>'input_revision'
                ELSE (result @> '{"status":"pending_handoff","ok":false}') IS NOT TRUE END)
              AND NOT EXISTS (SELECT FROM declarations d WHERE d.m IN (SELECT m FROM actual)
                AND NOT (attempt->'call_ids' ? d.id) AND (
                  (SELECT count(*) FROM receipts r WHERE r.id=d.id)<>1 OR
                  EXISTS (SELECT FROM receipts r WHERE r.id=d.id AND r.result->>'status' IN ('pending_handoff','resuming'))))
              AND (SELECT encode(sha256(convert_to('[' || string_agg((
                SELECT '{' || string_agg(to_jsonb(kv.k)::text || ':' || kv.v::text, ',' ORDER BY kv.k COLLATE "C") || '}'
                FROM jsonb_each(entry) kv(k,v)), ',' ORDER BY ord) || ']', 'UTF8')),'hex')
                FROM actual)=attempt->>'calls_sha256'
              AND (SELECT COALESCE(jsonb_object_agg(id,ref) FILTER (WHERE ref IS NOT NULL),'{}') FROM actual)
                  IS NOT DISTINCT FROM attempt->'references'
              AND (NOT EXISTS (SELECT FROM actual WHERE ref IS NOT NULL)
                OR (fresh#>>'{_content_response_v1,phase}'='proposed'
                    AND fresh#>>'{_content_response_v1,handoff_root_task_id}'=p_root_task_id::text
                    AND (SELECT jsonb_agg(entry ORDER BY ord) FROM actual WHERE ref IS NOT NULL)
                        IS NOT DISTINCT FROM fresh#>'{_content_response_v1,calls}'))
          ) IS TRUE
       THEN RAISE EXCEPTION 'CONTENT_ADOPTION_PROPOSAL_INVALID'; END IF;
     END;
   END IF;
 END;
 -- Rejected and committed saves are receipts, not new proposals.
 IF NULLIF(fresh#>'{_task_resume_attempt,references}', '{}'::jsonb) IS NOT NULL
    OR fresh#>'{_content_response_v1,handoff_root_task_id}' IS NOT NULL
    OR (NOT fresh ? '_task_resume_attempt' AND fresh#>>'{_content_response_v1,phase}'='proposed'
        AND EXISTS (SELECT FROM jsonb_array_elements(fresh#>'{_content_response_v1,calls}') e
                    WHERE (e->>'arguments')::jsonb ?| ARRAY['base','content_source'])) THEN
   DECLARE proposal jsonb := fresh->'_content_response_v1'; c jsonb; args jsonb; ref jsonb; doc jsonb;
     withdrawn boolean := proposal->>'phase'='superseded';
     updates jsonb:=COALESCE(fresh#>'{_task_user_changes,items}','[]');
   BEGIN
     IF NOT fresh ? '_task_resume_attempt'
        OR proposal->>'handoff_root_task_id' IS DISTINCT FROM p_root_task_id::text
        OR proposal->>'owner_task_id' IS DISTINCT FROM t.id::text
        OR COALESCE(proposal->>'phase','') NOT IN ('proposed','superseded')
        OR COALESCE(proposal->>'calls_sha256','') !~ '^[0-9a-f]{64}$'
        OR jsonb_typeof(proposal->'calls') IS DISTINCT FROM 'array'
        OR jsonb_array_length(proposal->'calls')=0
        -- Calls are flat native records. Arguments remain the original JSON string.
        OR proposal->>'calls_sha256' IS DISTINCT FROM (
          SELECT encode(sha256(convert_to('[' || string_agg((
            SELECT '{' || string_agg(to_jsonb(kv.k)::text || ':' || kv.v::text, ',' ORDER BY kv.k COLLATE "C") || '}'
            FROM jsonb_each(entry) kv(k,v)), ',' ORDER BY ord) || ']', 'UTF8')), 'hex')
          FROM jsonb_array_elements(proposal->'calls') WITH ORDINALITY z(entry,ord)) THEN
       RAISE EXCEPTION 'CONTENT_ADOPTION_PROPOSAL_INVALID';
     END IF;
     -- A historical batch is inert only after a verified later input and
     -- a verified resume receipt. Reconstruct request_window._input_parts over
     -- the full inbox for live proposals, strict prefixes for history.
     IF (withdrawn AND NOT fresh ? '_request_context_v1')
        OR (fresh ? '_request_context_v1' AND NOT EXISTS (
            SELECT FROM generate_series(CASE WHEN withdrawn THEN 0 ELSE jsonb_array_length(updates) END,
                        jsonb_array_length(updates) - withdrawn::int) n
            WHERE proposal->>'input_revision'=encode(sha256(convert_to(replace(
              jsonb_build_array(t.id::text,t.input_message_id::text,
                COALESCE(NULLIF(t.base_context_revision,0)::text,''),
                COALESCE((SELECT jsonb_agg(jsonb_build_array(v->>'event_id',v->>'message_sha256') ORDER BY i)
                  FROM jsonb_array_elements(updates) WITH ORDINALITY z(v,i) WHERE i<=n),'[]'::jsonb)
              )::text,', ',','),'UTF8')),'hex')))
     THEN RAISE EXCEPTION 'CONTENT_ADOPTION_PROPOSAL_INVALID'; END IF;
     IF NOT withdrawn THEN
       IF fresh#>'{_task_resume_attempt,references}'='{}'::jsonb THEN
         RAISE EXCEPTION 'CONTENT_ADOPTION_REFERENCE_INVALID';
       END IF;
       FOR c IN SELECT value FROM jsonb_array_elements(proposal->'calls') LOOP
         args := (c->>'arguments')::jsonb;
         ref := CASE WHEN c->>'name'='save_task_text' THEN args->'base' ELSE args->'content_source' END;
         SELECT (a->>'inline_text')::jsonb INTO doc FROM jsonb_array_elements(s.state->'artifacts') a
           WHERE a->>'id'=ref->>'artifact_id'
             AND a->'validations' ?| ARRAY['content.object.v2','content.object.v3']
             AND EXISTS (SELECT FROM jsonb_array_elements(s.state->'results') r WHERE r->'artifact_ids' ? (a->>'id'))
             AND (NOT ref ? 'sha256' OR ref->>'sha256'=a->>'sha256');
         IF doc IS NULL OR (ref ? 'revision' AND ref->'revision' IS DISTINCT FROM doc->'revision')
            OR jsonb_typeof(ref->'item_index') IS DISTINCT FROM 'number'
            OR ref->>'item_index' !~ '^[1-9][0-9]*$'
            OR (ref->>'item_index')::int > jsonb_array_length(doc#>'{document,items}')
            OR EXISTS (SELECT FROM jsonb_array_elements(s.state->'artifacts') newer
               WHERE CASE WHEN newer->'validations' ?| ARRAY['content.object.v2','content.object.v3'] THEN
                 (newer->>'inline_text')::jsonb->>'object_key'=doc->>'object_key'
                 AND (newer->>'inline_text')::jsonb->'revision' > doc->'revision' ELSE false END)
            OR EXISTS (SELECT FROM jsonb_array_elements(args->'updates') u WHERE
              jsonb_typeof(u->'item_index') IS DISTINCT FROM 'number' OR u->>'item_index' !~ '^[1-9][0-9]*$'
              OR (u->>'item_index')::int > jsonb_array_length(doc#>'{document,items}')
            )
            THEN RAISE EXCEPTION 'CONTENT_ADOPTION_REFERENCE_INVALID'; END IF;
       END LOOP;
     END IF;
   END;
 END IF;$y$;
 new_event text := $z$AND (SELECT count(*) FROM jsonb_array_elements(p_checkpoint#>'{_task_user_changes,items}') i
          WHERE i->>'event_id'=p_event_id)=1
     AND (p_checkpoint->'_task_direct_seen') ? p_event_id
     AND e->'attachments' IS NOT DISTINCT FROM directive->'attachments'
     AND (NOT e ? 'attachments' OR (
       jsonb_typeof(e->'attachments')='array' AND jsonb_array_length(e->'attachments') BETWEEN 1 AND 16
       AND NOT EXISTS (SELECT FROM jsonb_array_elements(e->'attachments') f WHERE
         COALESCE(f->>'kind','') NOT IN ('file','image') OR COALESCE(f->>'workspace_path','')=''
         OR COALESCE(f->>'resource_ref','') !~ '^fref1_.+')))$z$;
BEGIN
 IF strpos(guard_sql,new_guard)=0 THEN RAISE EXCEPTION 'Unexpected inbox contract'; END IF;
 guard_sql:=replace(guard_sql,new_guard,old_guard);
 IF strpos(adopt_sql,$n$cp-ARRAY['_task_user_changes','_task_direct_seen','messages'$n$)=0 THEN RAISE EXCEPTION 'Unexpected inbox contract'; END IF;
 adopt_sql:=replace(adopt_sql,$n$cp-ARRAY['_task_user_changes','_task_direct_seen','messages'$n$,$o$cp-ARRAY['messages'$o$);
 IF strpos(catalog_sql,$from$      'selected_images',COALESCE(cp.state#>'{_ecom_workflow,request_context,materials}','[]'::jsonb),$from$)=0 THEN RAISE EXCEPTION 'Unexpected input contract'; END IF;
 catalog_sql:=replace(catalog_sql,$from$      'selected_images',COALESCE(cp.state#>'{_ecom_workflow,request_context,materials}','[]'::jsonb),$from$,$to$      'focus',cp.state#>>'{_request_resolution_v1,focus}',
      'selected_images',COALESCE(cp.state#>'{_ecom_workflow,request_context,materials}','[]'::jsonb),
      'resolution',cp.state->'_request_resolution_v1',$to$);
 IF strpos(adopt_sql,$from$'_request_context_v1',$from$)=0 THEN RAISE EXCEPTION 'Unexpected input contract'; END IF;
 adopt_sql:=replace(adopt_sql,$from$'_request_context_v1',$from$,$to$'_request_context_v1','_request_resolution_v1',$to$);
 IF strpos(adopt_sql,$from$ cp:=source->'checkpoint';
 -- An authenticated capture may extend, never replace, the locked prefix.
 DECLARE expected jsonb:=p_payload->'_task_followup_input_checkpoint';
   prefix_items jsonb:=COALESCE(expected#>'{_task_user_changes,items}','[]');
   incoming jsonb; pending_event uuid;
 BEGIN
   IF s.root_task_id IS NULL OR s.revision IS DISTINCT FROM p_expected_revision
      OR s.state IS DISTINCT FROM source->'state' OR p_source_sha256 IS DISTINCT FROM source->>'source_sha256'
      OR (fresh-'_task_user_changes') IS DISTINCT FROM (expected-'_task_user_changes') THEN
     RAISE EXCEPTION 'TASK_FOLLOWUP_SOURCE_CHANGED';
   END IF;
   FOR pending_event IN SELECT id FROM public.conversation_control_events
       WHERE task_id=t.id AND event_type='steer' AND status='pending' ORDER BY event_sequence LOOP
     PERFORM public.capture_agent_task_user_change(t.id,p_execution_token,pending_event);
   END LOOP;
   SELECT state INTO fresh FROM public.conversation_turn_checkpoints WHERE task_id=t.id;
   incoming:=fresh#>'{_task_user_changes,items}';
   IF jsonb_array_length(incoming)>jsonb_array_length(prefix_items) THEN
     IF fresh#>>'{_task_user_changes,root_task_id}' IS DISTINCT FROM t.id::text
        OR EXISTS (SELECT FROM jsonb_array_elements(incoming) WITH ORDINALITY i(v,n)
           WHERE CASE WHEN n<=jsonb_array_length(prefix_items) THEN v IS DISTINCT FROM prefix_items->((n-1)::int)
             ELSE v->'delivered' IS DISTINCT FROM 'false'::jsonb OR v->>'owner_task_id' IS DISTINCT FROM t.id::text END)
        OR EXISTS (SELECT FROM jsonb_array_elements(prefix_items) v WHERE v->'delivered' IS DISTINCT FROM 'true'::jsonb
           OR NOT COALESCE(expected->'_task_direct_seen','[]') ? (v->>'event_id')) THEN
       RAISE EXCEPTION 'TASK_DIRECT_INPUT_CURSOR_INVALID';
     END IF;
     RETURN jsonb_build_object('outcome','input_changed','inbox',fresh->'_task_user_changes');
   END IF;
 END;$from$)=0 THEN RAISE EXCEPTION 'Unexpected input contract'; END IF;
 adopt_sql:=replace(adopt_sql,$from$ cp:=source->'checkpoint';
 -- An authenticated capture may extend, never replace, the locked prefix.
 DECLARE expected jsonb:=p_payload->'_task_followup_input_checkpoint';
   prefix_items jsonb:=COALESCE(expected#>'{_task_user_changes,items}','[]');
   incoming jsonb; pending_event uuid;
 BEGIN
   IF s.root_task_id IS NULL OR s.revision IS DISTINCT FROM p_expected_revision
      OR s.state IS DISTINCT FROM source->'state' OR p_source_sha256 IS DISTINCT FROM source->>'source_sha256'
      OR (fresh-'_task_user_changes') IS DISTINCT FROM (expected-'_task_user_changes') THEN
     RAISE EXCEPTION 'TASK_FOLLOWUP_SOURCE_CHANGED';
   END IF;
   FOR pending_event IN SELECT id FROM public.conversation_control_events
       WHERE task_id=t.id AND event_type='steer' AND status='pending' ORDER BY event_sequence LOOP
     PERFORM public.capture_agent_task_user_change(t.id,p_execution_token,pending_event);
   END LOOP;
   SELECT state INTO fresh FROM public.conversation_turn_checkpoints WHERE task_id=t.id;
   incoming:=fresh#>'{_task_user_changes,items}';
   IF jsonb_array_length(incoming)>jsonb_array_length(prefix_items) THEN
     IF fresh#>>'{_task_user_changes,root_task_id}' IS DISTINCT FROM t.id::text
        OR EXISTS (SELECT FROM jsonb_array_elements(incoming) WITH ORDINALITY i(v,n)
           WHERE CASE WHEN n<=jsonb_array_length(prefix_items) THEN v IS DISTINCT FROM prefix_items->((n-1)::int)
             ELSE v->'delivered' IS DISTINCT FROM 'false'::jsonb OR v->>'owner_task_id' IS DISTINCT FROM t.id::text END)
        OR EXISTS (SELECT FROM jsonb_array_elements(prefix_items) v WHERE v->'delivered' IS DISTINCT FROM 'true'::jsonb
           OR NOT COALESCE(expected->'_task_direct_seen','[]') ? (v->>'event_id')) THEN
       RAISE EXCEPTION 'TASK_DIRECT_INPUT_CURSOR_INVALID';
     END IF;
     RETURN jsonb_build_object('outcome','input_changed','inbox',fresh->'_task_user_changes');
   END IF;
 END;$from$,$to$ cp:=source->'checkpoint';$to$);
 EXECUTE catalog_sql;
 EXECUTE guard_sql;
 IF strpos(adopt_sql,new_start)=0 OR strpos(adopt_sql,new_end)=0 OR strpos(items_sql,new_event)=0 THEN
   RAISE EXCEPTION 'Unexpected adoption or media evidence contract';
 END IF;
 EXECUTE replace(replace(adopt_sql,new_start,old_start),new_end,old_end);
 EXECUTE replace(items_sql,new_event,old_event);
END $migration$;
DO $roots$
DECLARE definition text:=pg_get_functiondef('public.read_agent_content_followup(uuid,uuid,uuid)'::regprocedure);
BEGIN
 IF strpos(definition,$old$   chosen:=chosen||'{"multiple_roots":true}'::jsonb;
   SELECT jsonb_agg(jsonb_build_object('root_task_id',s.root_task_id,'confirmation_tool',rec->'confirmation_tool',$old$)=0 THEN RAISE EXCEPTION 'Unexpected followup catalog'; END IF;
 definition:=replace(definition,$old$   chosen:=chosen||'{"multiple_roots":true}'::jsonb;
   SELECT jsonb_agg(jsonb_build_object('root_task_id',s.root_task_id,'confirmation_tool',rec->'confirmation_tool',$old$,$new$   SELECT jsonb_agg(jsonb_build_object('root_task_id',s.root_task_id,$new$);
 IF strpos(definition,$old$'item_index',idx,'title',item->>'title','awaiting_confirmation',COALESCE((rec->'confirmation_items') @> jsonb_build_array(idx),false),$old$)=0 THEN RAISE EXCEPTION 'Unexpected followup catalog'; END IF;
 definition:=replace(definition,$old$'item_index',idx,'title',item->>'title','awaiting_confirmation',COALESCE((rec->'confirmation_items') @> jsonb_build_array(idx),false),$old$,$new$'item_index',idx,'title',item->>'title',$new$);
 EXECUTE definition;
END $roots$;
RESET ROLE;

