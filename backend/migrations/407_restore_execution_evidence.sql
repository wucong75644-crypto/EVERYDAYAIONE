-- Run only in one migration transaction with applications and consumers stopped.
-- Check the complete dual-397 history through 406 separately before admission.
-- No task, checkpoint, external order or billing rows are rewritten.
RESET ROLE;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '5s';
LOCK TABLE public.agent_task_states, public.conversation_turn_checkpoints IN SHARE ROW EXCLUSIVE MODE;

-- Function digest includes argument names/types/defaults, result, attributes,
-- language, per-function settings and exact body, including 398 host events.
DO $verify$
BEGIN
    IF (SELECT relowner FROM pg_class WHERE oid='public.agent_task_states'::regclass)
          IS DISTINCT FROM 'everydayai'::regrole::oid
       OR (SELECT relowner FROM pg_class WHERE oid='public.conversation_turn_checkpoints'::regclass)
          NOT IN ('everydayai'::regrole, 'everydayai_owner'::regrole)
    THEN RAISE EXCEPTION '407_UNSUPPORTED_OWNER'; END IF;

    IF EXISTS (
        WITH expected(signature, owner_name, acl, digest) AS (VALUES
        ('adopt_agent_task_followup(uuid,uuid,uuid,bigint,text,jsonb,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         '177064fb4bb99add6dd01023e59c5c6f36670a989b6e2b97fee181ead5eb9896'),
        ('agent_media_decision_items(jsonb,jsonb,text)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         '5a851233453b2068c04989ade0984369a0ce1d6620bbf859648edcd0f1e7b1a5'),
        ('agent_task_direct_extension_valid(jsonb,jsonb)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'b4a6cf26cba3a58c5449589b701ce8ff07656b8480c6922213f95d9d2999b6e9'),
        ('agent_task_direct_records_valid(jsonb)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         '4f0a49ef0d04c2590b6e39179c874a64ad187a9f4ce4831e9336a4de6ce93c7a'),
        ('agent_task_video_rejection_verified(jsonb)', 'everydayai_owner', '{everydayai_owner=X/everydayai_owner,everydayai=X/everydayai_owner}',
         '507349b44492e24b35e118f167db95fa83e2118894fcc8ee711e8c6b3e5441c4'),
        ('apply_agent_image_continuation(uuid,uuid,bigint,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         'c3931793e9e6c9af15453fc42fb0c37d49255fdf5e8766d721a5fd0100a0b825'),
        ('apply_agent_receipt_continuation(uuid,uuid,bigint,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         '49193e44d427a5c8ab0c209415c29080fb159fa8e394df91b4a3150bdae273a3'),
        ('guard_agent_task_user_changes()', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'd06d4c91deaf5c4a5c4389309a11fb17198492e3f308c41768afc4df2a10b2f3'),
        ('load_agent_image_continuation(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         '586c8e77f920dcd4c92ab76495e172d528be8fc49fbb56eceafe81d495edfcf5'),
        ('load_agent_receipt_continuation(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         'e9579c477a01d16ebe245b376e244b5dbe49012279e31791c2e1c7de6bf83d23'),
        ('read_agent_content_followup(uuid,uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         'e71b56343e518d7f3c89aa5191ae3fcaaa13b19d7ee190e8bc1130a230c0a219'),
        ('read_agent_request_context(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         '07fd33c96ec06462ab4d100d744f08bcb059e9f5fcbcc82a80cc72b95ac592b6')
        ), actual AS (
            SELECT oid::regprocedure::text AS signature, pg_get_userbyid(proowner)::text AS owner_name,
                   proacl::text AS acl, encode(sha256(convert_to(pg_get_functiondef(oid),'UTF8')),'hex') AS digest
              FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN (
        'adopt_agent_task_followup',
        'agent_media_decision_items',
        'agent_task_call_shape',
        'agent_task_direct_extension_valid',
        'agent_task_direct_records_valid',
        'agent_task_video_rejection_verified',
        'apply_agent_image_continuation',
        'apply_agent_receipt_continuation',
        'guard_agent_call_evidence',
        'guard_agent_task_user_changes',
        'load_agent_image_continuation',
        'load_agent_receipt_continuation',
        'read_agent_content_followup',
        'read_agent_request_context'
            )
        )
        SELECT FROM expected FULL JOIN actual USING (signature, owner_name, acl, digest)
         WHERE expected.signature IS NULL OR actual.signature IS NULL
    ) THEN RAISE EXCEPTION '407_RESTORED_FUNCTION_DRIFT'; END IF;

    -- Bind every non-internal trigger on both tables to its exact DDL and enabled mode.
    IF EXISTS (
        WITH expected(trigger_name, mode, digest) AS (VALUES
        ('agent_task_checkpoint_consistency', 'O', 'e9d433cd36025a2f82bdcdf1c18c678457e2e4fcfc4843faba8cc4be5346388f'),
        ('agent_task_closed_image_events', 'O', '2b43a8e5dbdb9730402fbd95dc763c0b142e453fbcc41cc85fb269b7f1ace851'),
        ('agent_task_direct_image_reuse_guard', 'O', 'd17efdcc979daade30a1fdefe07a2e7aae1f022c23aaf67cc72977955a7639f0'),
        ('agent_task_execution_policy_guard', 'O', 'a0ae8924a644b333593c514578cc353253883b5b9fd02c14aeab738f2477c052'),
        ('agent_task_image_reuse_guard', 'O', '5fe43e8218feaa0bb317867358b3b451b49251d75e48fe9f082955c1cea7355b'),
        ('agent_task_owner_marker', 'O', '8526b1c559d1159673318cde494d129bd74dab63eb82ffe9cb7f57f9bbef9d1f'),
        ('agent_task_receipt_wait', 'O', 'f0a65cc9bd84ad71b0e708be00bba439d934992abc64aa590b4e42910aa004ce'),
        ('agent_task_requirement_revision_guard', 'O', '045adb5ce9bd30832590a878bde30bf06130ee06dc766c4d00d85436429aef46'),
        ('agent_task_saved_plan_source_guard', 'O', 'f76c07c9921ebbaee5516ac38ad56e98e5592da43e7c53c524a954835a71150d'),
        ('agent_task_state_consistency', 'O', '1cbde79d1353b434d89176da7db70227ff6552b64d2cc6f43e8eabc73d177c55'),
        ('agent_task_user_changes_guard', 'O', '92fabe68679d3db09a244df8d08e4a730ca2e67c25656235b4ce63c5662bf953'),
        ('agent_task_video_wait', 'O', 'ee5254e0072afd1e966d7c0e43fd6aaa18b3be0684e2139f72b063c52f4733de'),
        ('mcp_operation_guard', 'O', '8894872ee3a7e30caa0eb3e810e3dbca9cc197e4aadf585c4128d6eea1119144')
        ), actual AS (
            SELECT tgname::text AS trigger_name, tgenabled::text AS mode,
                   encode(sha256(convert_to(pg_get_triggerdef(oid),'UTF8')),'hex') AS digest
              FROM pg_trigger
             WHERE NOT tgisinternal AND tgrelid IN (
                'public.conversation_turn_checkpoints'::regclass, 'public.agent_task_states'::regclass)
        )
        SELECT FROM expected FULL JOIN actual USING (trigger_name, mode, digest)
         WHERE expected.trigger_name IS NULL OR actual.trigger_name IS NULL
    ) THEN RAISE EXCEPTION '407_RESTORED_TRIGGER_DRIFT'; END IF;
END $verify$;
SET LOCAL ROLE everydayai;

-- Preserve one historical space-only line in the exact function source.
DO $adopt$
BEGIN
    EXECUTE $ddl$CREATE OR REPLACE FUNCTION public.adopt_agent_task_followup(p_task_id uuid, p_execution_token uuid, p_root_task_id uuid, p_expected_revision bigint, p_source_sha256 text, p_observation jsonb, p_payload jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE source jsonb; t public.tasks%ROWTYPE; s public.agent_task_states%ROWTYPE; cp jsonb; fresh jsonb; candidate jsonb:=p_payload->'_task_execution';
 saved jsonb; event uuid; directive uuid; checked jsonb; k text; quote text; before_skills jsonb; after_skills jsonb;
BEGIN
 -- Serialize with pause/cancel, new input and internal continuations.
 PERFORM 1 FROM public.conversations WHERE id=(SELECT conversation_id FROM public.tasks WHERE id=p_task_id) FOR UPDATE;
 SELECT * INTO t FROM public.tasks WHERE id=p_task_id FOR UPDATE;
 IF t.delivery_context->>'input_kind'='agent_task_followup' AND t.delivery_context->>'logical_task_id'=p_root_task_id::text
     AND t.delivery_context->>'source_revision'=p_expected_revision::text AND t.delivery_context->>'source_sha256'=p_source_sha256 THEN
   PERFORM public.read_agent_task_user_change_pending(t.id,p_execution_token,p_root_task_id);
   SELECT state INTO saved FROM public.conversation_turn_checkpoints WHERE task_id=t.id;
   RETURN jsonb_build_object('outcome','saved','payload',saved,'delivery_context',t.delivery_context);
 END IF;
 checked:=public.read_agent_content_followup(p_task_id,p_execution_token,p_root_task_id);
 source:=checked->'source';
 IF source IS NULL THEN RAISE EXCEPTION 'TASK_FOLLOWUP_SOURCE_CHANGED'; END IF;
 PERFORM 1 FROM public.tasks WHERE id=(source->>'source_owner_task_id')::uuid FOR UPDATE;
 SELECT * INTO s FROM public.agent_task_states WHERE root_task_id=p_root_task_id FOR UPDATE;
 SELECT state INTO fresh FROM public.conversation_turn_checkpoints WHERE task_id=t.id FOR UPDATE;
 cp:=source->'checkpoint';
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
 END;
$ddl$ || chr(32) || $ddl$
IF fresh ? '_request_context_v1' AND (
    p_payload->'_request_context_v1' IS DISTINCT FROM fresh->'_request_context_v1'
    OR p_payload->'_inline_media_action' IS DISTINCT FROM fresh->'_inline_media_action'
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
 ) THEN RAISE EXCEPTION 'REQUEST_CONTEXT_ADOPTION_MISMATCH'; END IF;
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
 END IF;
 IF s.root_task_id IS NULL OR s.root_task_id::text IS DISTINCT FROM source#>>'{state,root_task_id}' OR s.revision IS DISTINCT FROM p_expected_revision
    OR p_source_sha256 IS DISTINCT FROM source->>'source_sha256' OR s.state IS DISTINCT FROM source->'state'
    OR p_observation->>'relation' IS NULL OR p_observation->>'relation' NOT IN ('continue','amend')
    OR jsonb_typeof(p_observation->'evidence') IS DISTINCT FROM 'array' OR jsonb_array_length(p_observation->'evidence') NOT BETWEEN 1 AND 4 THEN
   RAISE EXCEPTION 'TASK_FOLLOWUP_REVIEW_UNCONFIRMED'; END IF;
 FOR quote IN SELECT jsonb_array_elements_text(p_observation->'evidence') LOOP
   IF length(btrim(quote))=0 OR position(quote in (source->>'message'))=0 THEN RAISE EXCEPTION 'TASK_FOLLOWUP_REVIEW_UNCONFIRMED'; END IF;
 END LOOP;
 IF (candidate-ARRAY['revision','status','model_rounds_used','execution_window']) IS DISTINCT FROM (s.state-ARRAY['revision','status','model_rounds_used','execution_window'])
    OR candidate->'revision' IS DISTINCT FROM to_jsonb(s.revision+1) OR candidate->>'status' IS DISTINCT FROM 'active'
    OR candidate->'model_rounds_used' IS DISTINCT FROM to_jsonb((s.state->>'model_rounds_used')::int+greatest(1,COALESCE((fresh->>'next_model_round')::integer,1)))
    OR candidate->'execution_window' IS DISTINCT FROM jsonb_build_object('input_message_id',t.input_message_id,'model_rounds_used',greatest(1,COALESCE((fresh->>'next_model_round')::integer,1)),'correction_count',0)
    OR p_payload->'next_model_round' IS DISTINCT FROM to_jsonb(greatest(1,COALESCE((fresh->>'next_model_round')::integer,1)))
    OR p_payload->'_historical_image_catalog_v1' IS DISTINCT FROM fresh->'_historical_image_catalog_v1'
    OR p_payload->'_task_followup_input_checkpoint' IS DISTINCT FROM fresh
    OR p_payload->'_task_followup' IS DISTINCT FROM jsonb_build_object('source_root_task_id',s.root_task_id,'input_message_id',t.input_message_id,'input_sha256',encode(sha256(convert_to(source->>'message','UTF8')),'hex'),'observation',p_observation)
    OR COALESCE(p_payload->'_task_followup_window_history','[]') IS DISTINCT FROM
       (COALESCE(cp->'_task_followup_window_history','[]')||CASE WHEN cp ? '_task_followup_input_checkpoint' THEN
          jsonb_build_array(jsonb_build_object('owner_task_id',s.owner_task_id,'checkpoint',cp->'_task_followup_input_checkpoint')) ELSE '[]'::jsonb END)
    OR jsonb_typeof(p_payload->'messages') IS DISTINCT FROM 'array'
    OR jsonb_array_length(p_payload->'messages')<>jsonb_array_length(cp->'messages')+jsonb_array_length(fresh->'messages')+1
    OR (p_payload#>'{messages,-1,_task_host_event,version}')::text IS DISTINCT FROM '1'
    OR p_payload->'messages'->-1 IS DISTINCT FROM jsonb_build_object('role','system','content','',
         '_task_host_event',jsonb_build_object('version',1,'kind','followup','source',t.input_message_id,
            'facts',jsonb_build_object('model_directed',COALESCE(s.state->'model_directed'='true'::jsonb,false))))
    OR EXISTS(SELECT 1 FROM jsonb_array_elements(cp->'messages') WITH ORDINALITY x(value,n) WHERE p_payload->'messages'->((n-1)::int) IS DISTINCT FROM value)
    OR EXISTS(SELECT 1 FROM jsonb_array_elements(fresh->'messages') WITH ORDINALITY x(value,n)
       WHERE p_payload->'messages'->((jsonb_array_length(cp->'messages')+n-1)::int) IS DISTINCT FROM value) THEN
    RAISE EXCEPTION 'TASK_FOLLOWUP_FACTS_CHANGED'; END IF;
 -- Preserve every opaque original checkpoint extension. Only original window
 -- metadata can be rebound; pins, rendered bodies and ceilings cannot change.
 FOREACH k IN ARRAY ARRAY['_request_context_v1','_request_response_v1','_historical_image_catalog_v1','_content_revision_reads_v1','_existing_image_recovery_v1'] LOOP
    IF p_payload->k IS DISTINCT FROM fresh->k THEN RAISE EXCEPTION 'TASK_FOLLOWUP_WINDOW_CONTEXT_CHANGED'; END IF;
 END LOOP;
 FOR k IN SELECT jsonb_object_keys(cp-ARRAY['_task_user_changes','_task_direct_seen','messages','content_blocks','checkpoint_kind','result_content','usage','credits_cost','tool_digest',
    '_task_bootstrap','_task_read_arguments','_task_usage','_continuation_input','_task_execution','_task_execution_expected_revision',
    'next_model_round','turn_index','_task_followup','_task_followup_input_checkpoint','_task_followup_window_history','skill_runtime','_skill_composition','_skill_composition_expected_revision','_ecom_workflow','_request_context_v1','_inline_media_action','_request_response_v1','_historical_image_catalog_v1','_content_revision_reads_v1','_existing_image_recovery_v1']) LOOP
    IF p_payload->k IS DISTINCT FROM cp->k THEN RAISE EXCEPTION 'TASK_FOLLOWUP_CONTEXT_CHANGED'; END IF;
 END LOOP;
 before_skills:=cp->'skill_runtime';after_skills:=p_payload->'skill_runtime';
 IF (before_skills-ARRAY['turn_id','composition']) IS DISTINCT FROM (after_skills-ARRAY['turn_id','composition'])
    OR (before_skills IS NOT NULL AND after_skills->>'turn_id' IS DISTINCT FROM t.turn_id::text)
    OR ((cp->'_skill_composition')-ARRAY['turn_id','revision','workflow_links']) IS DISTINCT FROM ((p_payload->'_skill_composition')-ARRAY['turn_id','revision','workflow_links'])
    OR ((cp->'_ecom_workflow')-'window_task_id') IS DISTINCT FROM ((p_payload->'_ecom_workflow')-'window_task_id') THEN
   RAISE EXCEPTION 'TASK_FOLLOWUP_METHOD_CHANGED'; END IF;
 INSERT INTO public.agent_task_events(root_task_id,actor_user_id,org_id,dedupe_key,expected_revision,payload,status,continuation_task_id)
 VALUES(s.root_task_id,s.actor_user_id,s.org_id,'user-followup:'||t.input_message_id::text,s.revision,
   jsonb_build_object('source_kind','user_followup','input_message_id',t.input_message_id,'observation',p_observation),'queued',t.id) RETURNING id INTO event;
 UPDATE public.tasks SET delivery_context=COALESCE(delivery_context,'{}')||jsonb_build_object('actor',true,'input_kind','agent_task_followup',
    'logical_task_id',s.root_task_id,'event_id',event,'source_owner_task_id',s.owner_task_id,'source_revision',s.revision,'source_sha256',p_source_sha256) WHERE id=t.id;
 saved:=public.save_agent_task_checkpoint(t.id,p_execution_token,'before_model',p_payload,s.revision);
 IF saved->>'outcome' IS DISTINCT FROM 'saved' THEN RAISE EXCEPTION 'TASK_FOLLOWUP_CHECKPOINT_UNCONFIRMED'; END IF;
 -- Real new user text enters the existing authenticated STEER review pipeline.
 directive:=(public.append_conversation_steer(t.conversation_id,t.id,t.turn_id,'user-followup:'||t.input_message_id::text,
    jsonb_build_object('message',source->>'message'))->>'event_id')::uuid;
 PERFORM public.capture_agent_task_user_change(t.id,p_execution_token,directive);
 UPDATE public.agent_task_events SET status='applied' WHERE id=event;
 SELECT state INTO saved FROM public.conversation_turn_checkpoints WHERE task_id=t.id;
 RETURN jsonb_build_object('outcome','saved','payload',saved,'delivery_context',(SELECT delivery_context FROM public.tasks WHERE id=t.id));
END $function$$ddl$;
END $adopt$;

CREATE OR REPLACE FUNCTION public.agent_media_decision_items(p_state jsonb, p_checkpoint jsonb, p_event_id text)
 RETURNS jsonb
 LANGUAGE plpgsql
 IMMUTABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE directive jsonb; event jsonb; registered jsonb; item jsonb; matches integer;
BEGIN
 IF p_checkpoint#>>'{_media_decisions_v1,version}' IS DISTINCT FROM '1'
    OR jsonb_typeof(p_checkpoint#>'{_media_decisions_v1,items}') IS DISTINCT FROM 'array' THEN RETURN '[]'::jsonb; END IF;
 SELECT count(*) INTO matches FROM jsonb_array_elements(p_checkpoint#>'{_media_decisions_v1,items}') p
   WHERE p->>'event_id'=p_event_id;
 IF matches<>1 THEN RETURN '[]'::jsonb; END IF;
 SELECT p INTO directive FROM jsonb_array_elements(p_checkpoint#>'{_media_decisions_v1,items}') p WHERE p->>'event_id'=p_event_id;
 SELECT e INTO event FROM jsonb_array_elements(COALESCE(p_checkpoint#>'{_task_user_changes,items}','[]'::jsonb)) e
   WHERE e->>'event_id'=p_event_id AND e->'delivered'='true'::jsonb AND (SELECT count(*) FROM jsonb_array_elements(p_checkpoint#>'{_task_user_changes,items}') i
          WHERE i->>'event_id'=p_event_id)=1
     AND (p_checkpoint->'_task_direct_seen') ? p_event_id
     AND e->'attachments' IS NOT DISTINCT FROM directive->'attachments'
     AND (NOT e ? 'attachments' OR (
       jsonb_typeof(e->'attachments')='array' AND jsonb_array_length(e->'attachments') BETWEEN 1 AND 16
       AND NOT EXISTS (SELECT FROM jsonb_array_elements(e->'attachments') f WHERE
         COALESCE(f->>'kind','') NOT IN ('file','image') OR COALESCE(f->>'workspace_path','')=''
         OR COALESCE(f->>'resource_ref','') !~ '^fref1_.+')));
 IF event IS NULL OR directive->>'owner_task_id' IS DISTINCT FROM event->>'owner_task_id'
    OR directive->>'message_sha256' IS DISTINCT FROM event->>'message_sha256'
    OR event->>'message_sha256' IS DISTINCT FROM encode(sha256(convert_to(event->>'message','UTF8')),'hex')
    OR COALESCE(directive->>'message_sha256','') !~ '^[a-f0-9]{64}$'
    OR COALESCE(directive->>'tool','') NOT IN ('generate_image','generate_video')
    OR jsonb_typeof(directive->'approved_items') IS DISTINCT FROM 'array'
    OR jsonb_array_length(directive->'approved_items') NOT BETWEEN 1 AND 100 THEN RETURN '[]'::jsonb; END IF;
 SELECT (a->>'inline_text')::jsonb INTO registered FROM jsonb_array_elements(p_state->'artifacts') a
   WHERE a->>'id'=directive->>'artifact_id' AND a->'validations' ?| ARRAY['content.object.v2','content.object.v3']
     AND EXISTS(SELECT FROM jsonb_array_elements(p_state->'results') r WHERE r->'artifact_ids' ? (a->>'id'));
 IF registered IS NULL OR registered->>'object_key' IS DISTINCT FROM directive->>'object_key'
    OR registered->'revision' IS DISTINCT FROM directive->'revision'
    OR registered->>'confirmation_tool' IS DISTINCT FROM directive->>'tool'
    OR jsonb_typeof(registered->'confirmation_items') IS DISTINCT FROM 'array'
    OR jsonb_array_length(registered->'confirmation_items')=0 THEN RETURN '[]'::jsonb; END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(directive->'approved_items') LOOP
   IF jsonb_typeof(item)<>'number' OR item::text !~ '^(100|[1-9][0-9]?)$'
      OR NOT registered->'confirmation_items' @> jsonb_build_array(item)
      OR jsonb_array_length(registered#>'{document,items}') < (item::text)::integer THEN RETURN '[]'::jsonb; END IF;
 END LOOP;
 IF (SELECT count(DISTINCT value) FROM jsonb_array_elements(directive->'approved_items'))<>jsonb_array_length(directive->'approved_items') THEN RETURN '[]'::jsonb; END IF;
 RETURN directive->'approved_items';
EXCEPTION WHEN invalid_text_representation OR invalid_parameter_value THEN RETURN '[]'::jsonb;
END $function$;

CREATE FUNCTION public.agent_task_call_shape(p_state jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 IMMUTABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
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
END $function$;
REVOKE ALL ON FUNCTION public.agent_task_call_shape(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.agent_task_call_shape(jsonb) TO everydayai_owner;

CREATE OR REPLACE FUNCTION public.agent_task_direct_extension_valid(p_old jsonb, p_new jsonb)
 RETURNS boolean
 LANGUAGE plpgsql
 IMMUTABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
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
END $function$;

CREATE OR REPLACE FUNCTION public.agent_task_direct_records_valid(p_state jsonb)
 RETURNS boolean
 LANGUAGE plpgsql
 IMMUTABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE binding jsonb; projected jsonb;
BEGIN
 IF jsonb_typeof(p_state->'call_bindings') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
 FOR binding IN SELECT value FROM jsonb_array_elements(p_state->'call_bindings') WHERE value ? 'media_slot' LOOP
   IF COALESCE(binding->>'media_slot','') !~ '^object-[a-f0-9]{32}:(100|[1-9][0-9]?)$'
      OR binding->>'tool_name' NOT IN ('generate_image','generate_video') THEN RETURN false; END IF;
   IF NOT EXISTS (
     SELECT 1 FROM jsonb_array_elements(p_state->'artifacts') AS asset(value)
     JOIN LATERAL (
       SELECT CASE WHEN asset.value->'validations' ?| ARRAY['content.object.v2','content.object.v3']
                   THEN (asset.value->>'inline_text')::jsonb END AS body
     ) AS registered ON registered.body IS NOT NULL
     WHERE registered.body->>'object_key'=split_part(binding->>'media_slot', ':', 1)
       AND registered.body->>'confirmation_tool'=binding->>'tool_name'
       AND jsonb_array_length(registered.body->'confirmation_items')>0
       AND jsonb_array_length(registered.body#>'{document,items}')>=split_part(binding->>'media_slot', ':', 2)::integer
       AND EXISTS(SELECT FROM jsonb_array_elements(p_state->'results') r
                  WHERE r->'artifact_ids' ? (asset.value->>'id'))
   ) THEN RETURN false; END IF;
 END LOOP;
 IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_state->'call_bindings') b
             GROUP BY b->>'step_id' HAVING count(DISTINCT COALESCE(b->>'media_slot',''))>1) THEN RETURN false; END IF;
 SELECT jsonb_agg(value-'media_slot' ORDER BY ordinal) INTO projected
   FROM jsonb_array_elements(p_state->'call_bindings') WITH ORDINALITY AS row(value,ordinal);
 RETURN COALESCE(public.agent_task_direct_records_valid_before377(
     public.agent_task_call_shape(
       jsonb_set(p_state,'{call_bindings}',COALESCE(projected,'[]'::jsonb)))),false);
END $function$;

CREATE FUNCTION public.guard_agent_call_evidence()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog', 'public'
AS $function$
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
END $function$;
REVOKE ALL ON FUNCTION public.guard_agent_call_evidence() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.guard_agent_call_evidence() TO everydayai_owner;

CREATE OR REPLACE FUNCTION public.guard_agent_task_user_changes()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE oldbox jsonb; box jsonb:=NEW.state->'_task_user_changes'; owner public.tasks%ROWTYPE;
 item jsonb; prior jsonb; e public.conversation_control_events%ROWTYPE; src public.tasks%ROWTYPE; root uuid; ordinal bigint;
BEGIN
 IF TG_OP='UPDATE' THEN oldbox:=OLD.state->'_task_user_changes'; END IF;
 IF NEW.state->>'checkpoint_kind' = 'commit_ready' AND (
   EXISTS (SELECT FROM public.conversation_control_events incoming
            WHERE incoming.task_id=NEW.task_id AND incoming.event_type='steer' AND incoming.status='pending'
              AND incoming.payload ? 'attachments')
   OR EXISTS (SELECT FROM jsonb_array_elements(COALESCE(box->'items','[]'::jsonb)) entry(pending_item)
              WHERE pending_item ? 'attachments' AND pending_item->'delivered' IS DISTINCT FROM 'true'::jsonb)
 ) THEN
   RAISE EXCEPTION 'ACTOR_STEER_ATTACHMENT_BEFORE_COMMIT' USING ERRCODE='40001';
 END IF;
 IF box IS NOT DISTINCT FROM oldbox THEN RETURN NEW; END IF;
 IF box IS NULL OR (box-ARRAY['version','root_task_id','items'])<>'{}'::jsonb OR box->'version' IS DISTINCT FROM '1'::jsonb OR jsonb_typeof(box->'items') IS DISTINCT FROM 'array'
    OR jsonb_array_length(box->'items')>32 OR octet_length(box::text)>300000 THEN
   RAISE EXCEPTION 'TASK_USER_CHANGE_INBOX_INVALID' USING ERRCODE='42501';
 END IF;
 SELECT * INTO owner FROM public.tasks WHERE id=NEW.task_id;
 root:=COALESCE((NEW.state#>>'{_task_execution,root_task_id}')::uuid,(NEW.state#>>'{_task_bootstrap,input,task_id}')::uuid);
 IF root IS NULL OR box->>'root_task_id' IS DISTINCT FROM root::text OR owner.id IS NULL THEN
   RAISE EXCEPTION 'TASK_USER_CHANGE_SCOPE_INVALID' USING ERRCODE='42501';
 END IF;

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
 IF oldbox IS NOT NULL AND (oldbox->>'root_task_id' IS DISTINCT FROM box->>'root_task_id'
   OR jsonb_array_length(box->'items')<jsonb_array_length(oldbox->'items')) THEN
   RAISE EXCEPTION 'TASK_USER_CHANGE_HISTORY_IMMUTABLE' USING ERRCODE='42501';
 END IF;
 IF (SELECT count(*)<>count(DISTINCT value->>'event_id') FROM jsonb_array_elements(box->'items')) THEN
   RAISE EXCEPTION 'TASK_USER_CHANGE_INBOX_INVALID' USING ERRCODE='42501';
 END IF;
 FOR item,ordinal IN SELECT value, ordinality FROM jsonb_array_elements(box->'items') WITH ORDINALITY LOOP
   prior:=oldbox->'items'->((ordinal-1)::integer);
   IF prior IS NOT NULL AND ((prior-'delivered') IS DISTINCT FROM (item-'delivered')
       OR (prior->'delivered'='true'::jsonb AND item->'delivered' IS DISTINCT FROM 'true'::jsonb)) THEN
     RAISE EXCEPTION 'TASK_USER_CHANGE_HISTORY_IMMUTABLE' USING ERRCODE='42501';
   END IF;
   SELECT * INTO e FROM public.conversation_control_events WHERE id=(item->>'event_id')::uuid;
   SELECT * INTO src FROM public.tasks WHERE id=e.task_id;
   IF e.id IS NULL OR e.event_type IS DISTINCT FROM 'steer' OR e.status NOT IN ('pending','applied')
       OR src.id IS NULL OR src.type IS DISTINCT FROM 'chat' OR src.conversation_id IS DISTINCT FROM owner.conversation_id
       OR e.task_id::text IS DISTINCT FROM item->>'owner_task_id' OR e.conversation_id<>owner.conversation_id
       OR e.turn_id IS DISTINCT FROM src.turn_id OR src.user_id<>owner.user_id OR src.org_id IS DISTINCT FROM owner.org_id
       OR (src.id<>root AND src.delivery_context->>'logical_task_id' IS DISTINCT FROM root::text)
       OR jsonb_typeof(item->'message') IS DISTINCT FROM 'string'
       OR item->>'message' IS DISTINCT FROM btrim(e.payload->>'message')
       OR length(item->>'message') NOT BETWEEN 1 AND 20000
       OR item->>'message_sha256' IS DISTINCT FROM encode(sha256(convert_to(item->>'message','UTF8')),'hex')
       OR item->'attachments' IS DISTINCT FROM e.payload->'attachments'
       OR (item ? 'attachments' AND NOT public.valid_conversation_steer_attachments(item->'attachments'))
       OR jsonb_typeof(item->'delivered') IS DISTINCT FROM 'boolean'
       OR (item-ARRAY['event_id','owner_task_id','message','message_sha256','delivered','attachments'])<>'{}'::jsonb THEN
     RAISE EXCEPTION 'TASK_USER_CHANGE_SOURCE_INVALID' USING ERRCODE='42501';
   END IF;
 END LOOP;
 RETURN NEW;
END $function$;

CREATE OR REPLACE FUNCTION public.read_agent_content_followup(p_task_id uuid, p_execution_token uuid, p_root_task_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE t public.tasks%ROWTYPE; s public.agent_task_states%ROWTYPE; cp jsonb; text_value text; chosen jsonb; groups jsonb := '[]'::jsonb; extra jsonb;
BEGIN
 SELECT * INTO t FROM public.tasks WHERE id=p_task_id;
 IF SESSION_USER<>'everydayai' OR t.id IS NULL OR t.type IS DISTINCT FROM 'chat' OR t.status IS DISTINCT FROM 'running'
    OR (t.delivery_context @> '{"actor":true}') IS NOT TRUE
    OR t.execution_token IS DISTINCT FROM p_execution_token OR t.lease_expires_at IS NULL OR t.lease_expires_at<=now()
    OR t.user_id::text IS DISTINCT FROM NULLIF(current_setting('app.actor_user_id',true),'')
    OR t.org_id IS DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid
    OR current_setting('app.access_kind',true) IS DISTINCT FROM 'runtime'
    OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=t.user_id AND status::text='active')
    OR (t.org_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.org_members m JOIN public.organizations o ON o.id=m.org_id
        WHERE m.user_id=t.user_id AND m.org_id=t.org_id AND m.status='active' AND o.status='active')) THEN
   RAISE EXCEPTION 'TASK_FOLLOWUP_SCOPE_DENIED' USING ERRCODE='42501'; END IF;
 IF EXISTS(SELECT 1 FROM public.conversation_turn_checkpoints WHERE task_id=t.id AND (state ? '_task_execution' OR state ? '_task_followup'))
    OR t.execution_mode IS DISTINCT FROM 'serial' OR NOT EXISTS(SELECT 1 FROM public.conversations WHERE id=t.conversation_id AND scope_type='user' AND user_id=t.user_id) THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
 SELECT string_agg(part->>'text',E'\n' ORDER BY n) INTO text_value
 FROM public.messages m,jsonb_array_elements(m.content::jsonb) WITH ORDINALITY x(part,n)
 WHERE m.id=t.input_message_id AND m.role='user' AND m.conversation_id=t.conversation_id AND m.turn_id IS NOT DISTINCT FROM t.turn_id AND part->>'type'='text';
 text_value:=btrim(text_value);
 IF text_value IS NULL OR length(text_value) NOT BETWEEN 1 AND 20000 THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
 FOR s IN SELECT logical.* FROM public.agent_task_states logical JOIN public.tasks owner ON owner.id=logical.owner_task_id
 JOIN public.messages m ON m.id=owner.assistant_message_id
 WHERE (p_root_task_id IS NULL OR logical.root_task_id=p_root_task_id) AND logical.actor_user_id=t.user_id AND logical.org_id IS NOT DISTINCT FROM t.org_id AND logical.conversation_id=t.conversation_id
   AND logical.owner_task_id<>t.id AND owner.status='completed' AND owner.queue_sequence<t.queue_sequence
   AND owner.type='chat' AND owner.execution_mode='serial' AND owner.user_id=t.user_id
   AND owner.org_id IS NOT DISTINCT FROM t.org_id AND owner.conversation_id=t.conversation_id
   AND owner.input_message_id<>t.input_message_id AND logical.state->>'image_binding_version'='3'
   AND logical.state#>>'{execution_identity,context_scope}'='user' AND logical.state#>>'{execution_identity,workspace_owner_id}'=t.user_id::text
   AND logical.state->'branch_id'='null'::jsonb AND logical.state->>'status' NOT IN ('cancelled','failed','paused')
   AND m.role='assistant' AND m.conversation_id=t.conversation_id AND m.status='completed' AND m.context_revision>0 AND m.context_revision<=t.base_context_revision
   AND NOT EXISTS(SELECT 1 FROM public.agent_task_events e WHERE e.root_task_id=logical.root_task_id AND e.status='queued')
 ORDER BY owner.queue_sequence DESC LIMIT 32 LOOP
 SELECT state INTO cp FROM public.conversation_turn_checkpoints WHERE task_id=s.owner_task_id;
 IF cp->'_task_execution' IS DISTINCT FROM s.state THEN
   IF chosen IS NULL THEN RAISE EXCEPTION 'TASK_FOLLOWUP_SOURCE_MISSING'; END IF;
   CONTINUE;
 END IF;
 IF t.request_params ? '_selected_skill' AND (
     t.request_params#>>'{_selected_skill,skill_id}' IS DISTINCT FROM cp#>>'{skill_runtime,manual_skill_id}'
     OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(cp#>'{skill_runtime,directory}') d
         WHERE d->>'skill_key'=t.request_params#>>'{_selected_skill,skill_id}' AND d->>'revision'=t.request_params#>>'{_selected_skill,revision}')) THEN
   CONTINUE; END IF;
 IF chosen IS NULL THEN
 chosen:=jsonb_build_object('execution_window_version',1,'state',s.state,'checkpoint',cp,
   'source_sha256',encode(sha256(convert_to(cp::text,'UTF8')),'hex'),'source_owner_task_id',s.owner_task_id,
   'message',text_value,'input_message_id',t.input_message_id);
 ELSIF s.state->>'model_directed'='true' THEN
   chosen:=chosen||'{"multiple_roots":true}'::jsonb;
   SELECT jsonb_agg(jsonb_build_object('root_task_id',s.root_task_id,'confirmation_tool',rec->'confirmation_tool','creation_task_id',a->>'source_task_id','artifact_id',a->>'id',
           'revision',rec->'revision','title',rec#>>'{document,title}',
           'uploads',(SELECT COALESCE(jsonb_agg(jsonb_build_object('name',img->'name','reference',
               jsonb_build_object('message_id',img#>'{reference,message_id}','content_index',img#>'{reference,content_index}'))
               ORDER BY n),'[]'::jsonb) FROM jsonb_array_elements(rec->'source_images') WITH ORDINALITY v(img,n)
               WHERE img#>>'{reference,message_id}' IS NOT NULL),'items',
           (SELECT jsonb_agg(jsonb_build_object('item_index',idx,'title',item->>'title','awaiting_confirmation',COALESCE((rec->'confirmation_items') @> jsonb_build_array(idx),false),
                'options',COALESCE(item->'options','{}'::jsonb),
                'has_bound_inputs',EXISTS(SELECT 1 FROM jsonb_array_elements(COALESCE(item->'materials','[]'::jsonb)) material
                    WHERE material->>'usage'='input')) ORDER BY idx)
            FROM jsonb_array_elements(rec#>'{document,items}') WITH ORDINALITY v(item,idx))))
     INTO extra FROM (
       SELECT DISTINCT ON (r->>'object_key') artifact a,r rec FROM jsonb_array_elements(s.state->'artifacts') artifact
       CROSS JOIN LATERAL (SELECT (artifact->>'inline_text')::jsonb) x(r)
       WHERE artifact->'validations' ?| ARRAY['content.object.v2','content.object.v3']
         AND EXISTS(SELECT 1 FROM jsonb_array_elements(s.state->'results') result
                    WHERE result->'artifact_ids' ? (artifact->>'id'))
       ORDER BY r->>'object_key',(r->>'revision')::integer DESC
     ) latest;
   groups:=groups||COALESCE(extra,'[]'::jsonb);
 END IF;
 END LOOP;
 IF chosen IS NULL THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
 RETURN jsonb_build_object('outcome','found','source',chosen||jsonb_build_object('host_event_version',1),'other_groups',groups);
END $function$;

CREATE OR REPLACE FUNCTION public.read_agent_request_context(p_task_id uuid, p_execution_token uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE t public.tasks%ROWTYPE; rows jsonb; images jsonb; turn_numbers jsonb;
BEGIN
 SELECT * INTO t FROM public.tasks WHERE id=p_task_id;
 IF SESSION_USER<>'everydayai' OR t.id IS NULL OR t.type IS DISTINCT FROM 'chat' OR t.status IS DISTINCT FROM 'running'
    OR (t.delivery_context @> '{"actor":true}') IS NOT TRUE OR t.execution_mode IS DISTINCT FROM 'serial'
    OR t.execution_token IS DISTINCT FROM p_execution_token OR t.lease_expires_at IS NULL OR t.lease_expires_at<=now()
    OR t.user_id::text IS DISTINCT FROM NULLIF(current_setting('app.actor_user_id',true),'')
    OR t.org_id IS DISTINCT FROM NULLIF(current_setting('app.org_id',true),'')::uuid
    OR current_setting('app.access_kind',true) IS DISTINCT FROM 'runtime'
    OR NOT EXISTS(SELECT 1 FROM public.users WHERE id=t.user_id AND status::text='active')
    OR NOT EXISTS(SELECT 1 FROM public.conversations WHERE id=t.conversation_id AND scope_type='user' AND user_id=t.user_id)
    OR (t.org_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.org_members m JOIN public.organizations o ON o.id=m.org_id
         WHERE m.user_id=t.user_id AND m.org_id=t.org_id AND m.status='active' AND o.status='active')) THEN
   RAISE EXCEPTION 'REQUEST_CONTEXT_SCOPE_DENIED' USING ERRCODE='42501';
 END IF;
 -- Number visible user messages, not assistant events, worker continuations or
 -- positions inside the limited recent-request window. The pending input is last.
 SELECT COALESCE(jsonb_object_agg(id::text,ordinal),'{}'::jsonb) INTO turn_numbers FROM (
   SELECT id,row_number() OVER (ORDER BY COALESCE(context_revision,t.base_context_revision+1),created_at,id) ordinal
   FROM public.messages WHERE conversation_id=t.conversation_id AND role='user'
     AND (id=t.input_message_id OR status='completed' AND context_revision>0 AND context_revision<=t.base_context_revision)
 ) numbered;
 SELECT COALESCE(jsonb_agg(entry ORDER BY seq DESC),'[]'::jsonb) INTO rows FROM (
   SELECT owner.queue_sequence seq, jsonb_build_object(
      'message_id',m.id,'task_id',owner.id,'root_task_id',COALESCE(owner.delivery_context->>'logical_task_id',owner.id::text),
      'context_revision',m.context_revision,'turn_number',turn_numbers->m.id::text,
      'source_sha256',encode(sha256(convert_to(m.content::jsonb::text,'UTF8')),'hex'),
      'text_excerpt',left((SELECT string_agg(p->>'text',E'\n' ORDER BY n)
         FROM jsonb_array_elements(m.content::jsonb) WITH ORDINALITY a(p,n) WHERE p->>'type'='text'),4000),
      'text_requires_read',length((SELECT string_agg(p->>'text',E'\n' ORDER BY n)
         FROM jsonb_array_elements(m.content::jsonb) WITH ORDINALITY a(p,n) WHERE p->>'type'='text'))>4000,
      'text_part_indices',(SELECT COALESCE(jsonb_agg(n-1),'[]'::jsonb)
         FROM jsonb_array_elements(m.content::jsonb) WITH ORDINALITY a(p,n) WHERE p->>'type'='text'),
      'images',(SELECT COALESCE(jsonb_agg(jsonb_build_object('name',p->>'name','reference',
         jsonb_build_object('message_id',m.id,'content_index',n-1),
         'client_reference',CASE WHEN p->>'source_message_id' IS NOT NULL THEN jsonb_build_object(
            'message_id',p->>'source_message_id','content_index',p->'source_content_index') END) ORDER BY n),'[]'::jsonb)
         FROM jsonb_array_elements(m.content::jsonb) WITH ORDINALITY a(p,n)
         WHERE p->>'type' IN ('image','image_url','input_image') OR p->>'type'='file' AND p->>'mime_type' LIKE 'image/%'),
      'intent',COALESCE(cp.state#>>'{_ecom_workflow,intent}',owner.request_params#>>'{_ecom_workflow,intent}'),
      'selected_images',COALESCE(cp.state#>'{_ecom_workflow,request_context,materials}','[]'::jsonb),
      'has_execution_state',cp.state ? '_task_execution',
      'task_status',owner.status) entry
   FROM public.tasks owner JOIN public.messages m ON m.id=owner.input_message_id
   LEFT JOIN public.conversation_turn_checkpoints cp ON cp.task_id=owner.id
   WHERE owner.conversation_id=t.conversation_id AND owner.user_id=t.user_id AND owner.org_id IS NOT DISTINCT FROM t.org_id
     AND owner.type='chat' AND owner.execution_mode='serial' AND owner.queue_sequence<=t.queue_sequence
     AND COALESCE(owner.delivery_context->>'input_kind','') NOT IN ('agent_task_continuation')
     AND m.role='user' AND m.conversation_id=t.conversation_id
     AND (m.id=t.input_message_id OR m.status='completed' AND m.context_revision>0 AND m.context_revision<=t.base_context_revision)
   ORDER BY owner.queue_sequence DESC LIMIT 12
 ) recent;
 -- Resolve display occurrences to their verified original image in this frozen scope.
 WITH RECURSIVE recent AS (
   SELECT m.id display_mid,(n-1)::int display_idx,m.context_revision display_rev,
          m.id mid,(n-1)::int idx,p,m.content::jsonb body,m.role,m.context_revision rev,
          0 depth,ARRAY[m.id::text||':'||(n-1)::text] visited
   FROM public.messages m CROSS JOIN LATERAL jsonb_array_elements(m.content::jsonb) WITH ORDINALITY a(p,n)
   WHERE m.conversation_id=t.conversation_id AND m.org_id IS NOT DISTINCT FROM t.org_id
     AND m.role='assistant' AND m.status='completed' AND m.context_revision>0
     AND m.context_revision<=t.base_context_revision AND p->>'type'='image'
   ORDER BY m.context_revision DESC,n LIMIT 16
 ), origins AS (
   SELECT * FROM recent
   UNION ALL
   SELECT o.display_mid,o.display_idx,o.display_rev,m.id,i.idx,m.content::jsonb->i.idx,
          m.content::jsonb,m.role,m.context_revision,o.depth+1,o.visited||(m.id::text||':'||i.idx::text)
   FROM origins o
   JOIN public.messages m ON m.id::text=o.p->>'source_message_id'
   CROSS JOIN LATERAL (SELECT CASE WHEN o.p->>'source_content_index' ~ '^[0-9]{1,6}$'
                                  THEN (o.p->>'source_content_index')::int END idx) i
   WHERE m.conversation_id=t.conversation_id AND m.org_id IS NOT DISTINCT FROM t.org_id
     AND m.status='completed' AND m.role IN ('user','assistant') AND m.context_revision>0
     AND m.context_revision<=t.base_context_revision AND o.depth<16
     AND m.content::jsonb->i.idx->>'type'='image'
     AND NOT (m.id::text||':'||i.idx::text)=ANY(o.visited)
 ), actual AS (
   SELECT * FROM origins WHERE p->>'source_message_id' IS NULL
 ), distinct_images AS (
   SELECT DISTINCT ON(mid,idx) * FROM actual ORDER BY mid,idx,display_rev DESC
 )
 SELECT COALESCE(jsonb_agg(entry ORDER BY display_rev DESC),'[]'::jsonb) INTO images FROM (
   SELECT o.display_rev,jsonb_build_object('source_message_id',o.mid,'content_index',o.idx,
     'source_sha256',encode(sha256(convert_to(o.body::text,'UTF8')),'hex'),
     'name',o.p->>'name','task_id',native.id,
     'origin_kind',CASE WHEN o.role='user' THEN 'user_upload'
                        WHEN native.id IS NOT NULL THEN 'generated_result' ELSE 'assistant_image' END,
     'original_turn',CASE WHEN o.role='user' THEN turn_numbers->o.mid::text ELSE turn_numbers->parent.input_message_id::text END,
     'generated_for_message_id',parent.input_message_id,'generated_for_turn',turn_numbers->parent.input_message_id::text,
     'root_task_id',COALESCE(parent.delivery_context->>'logical_task_id',parent.id::text),
     'displayed_in',(SELECT COALESCE(jsonb_agg(jsonb_build_object('message_id',a.display_mid,'content_index',a.display_idx,
                        'display_message_id',a.display_mid,
                        'turn_number',(SELECT turn_numbers->u.id::text FROM public.messages u
                          WHERE u.conversation_id=t.conversation_id AND u.org_id IS NOT DISTINCT FROM t.org_id
                            AND u.role='user' AND u.status='completed' AND u.context_revision>0
                            AND u.context_revision<=a.display_rev ORDER BY u.context_revision DESC LIMIT 1))
                        ORDER BY a.display_rev DESC),'[]'::jsonb)
                     FROM actual a WHERE a.mid=o.mid AND a.idx=o.idx AND (a.display_mid<>o.mid OR a.display_idx<>o.idx))) entry
   FROM distinct_images o
   LEFT JOIN public.tasks native ON native.id::text=o.p->>'task_id' AND native.user_id=t.user_id
     AND native.org_id IS NOT DISTINCT FROM t.org_id AND native.conversation_id=t.conversation_id
   LEFT JOIN public.tasks parent ON parent.id::text=native.request_params#>>'{_media_request_v1,origin,parent_task_id}'
     AND parent.user_id=t.user_id AND parent.org_id IS NOT DISTINCT FROM t.org_id AND parent.conversation_id=t.conversation_id
 ) actual_images;
 RETURN jsonb_build_object('version',1,'catalog_version',2,'input_message_id',t.input_message_id,'context_revision',t.base_context_revision,
                           'requests',rows,'image_results',images,'image_provenance_version',1);
END $function$;

CREATE TRIGGER task_evidence_guard AFTER INSERT OR UPDATE OF state ON public.agent_task_states
    FOR EACH ROW EXECUTE FUNCTION public.guard_agent_call_evidence();
DO $checkpoint$
BEGIN
    IF (SELECT relowner FROM pg_class WHERE oid='public.conversation_turn_checkpoints'::regclass)
        = 'everydayai_owner'::regrole THEN
        SET LOCAL ROLE everydayai_owner;
    ELSE
        SET LOCAL ROLE everydayai;
    END IF;
END $checkpoint$;
CREATE TRIGGER task_image_evidence_guard BEFORE INSERT OR UPDATE OF state ON public.conversation_turn_checkpoints
    FOR EACH ROW EXECUTE FUNCTION public.guard_agent_call_evidence();
RESET ROLE;

-- Function digest includes argument names/types/defaults, result, attributes,
-- language, per-function settings and exact body, including 398 host events.
DO $verify$
BEGIN
    IF (SELECT relowner FROM pg_class WHERE oid='public.agent_task_states'::regclass)
          IS DISTINCT FROM 'everydayai'::regrole::oid
       OR (SELECT relowner FROM pg_class WHERE oid='public.conversation_turn_checkpoints'::regclass)
          NOT IN ('everydayai'::regrole, 'everydayai_owner'::regrole)
    THEN RAISE EXCEPTION '407_UNSUPPORTED_OWNER'; END IF;

    IF EXISTS (
        WITH expected(signature, owner_name, acl, digest) AS (VALUES
        ('adopt_agent_task_followup(uuid,uuid,uuid,bigint,text,jsonb,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         '75deb618c28e6af0b63e84e059b463dd851cf6e3915a7c9d6e97e3f70ed28817'),
        ('agent_media_decision_items(jsonb,jsonb,text)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'dc74eaec20f6efe4ed3cd15debb99cea7811a24a97335e6365154c20039b8106'),
        ('agent_task_call_shape(jsonb)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'd45475e2c05c869dfec4be20436c02ebb45c5d71922f55859a649bce052a266c'),
        ('agent_task_direct_extension_valid(jsonb,jsonb)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         '7d9d5d9ff22c7e6854df489240a8ba2a8f6a8ea4fdb1d71b66caef499554ad7c'),
        ('agent_task_direct_records_valid(jsonb)', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'ddadf518a2d1f022b15eec434c788da6ec69e234d4c2d6374e1d55cfaf2ac5b7'),
        ('agent_task_video_rejection_verified(jsonb)', 'everydayai_owner', '{everydayai_owner=X/everydayai_owner,everydayai=X/everydayai_owner}',
         '507349b44492e24b35e118f167db95fa83e2118894fcc8ee711e8c6b3e5441c4'),
        ('apply_agent_image_continuation(uuid,uuid,bigint,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         'c3931793e9e6c9af15453fc42fb0c37d49255fdf5e8766d721a5fd0100a0b825'),
        ('apply_agent_receipt_continuation(uuid,uuid,bigint,jsonb)', 'everydayai', '{everydayai=X/everydayai}',
         '49193e44d427a5c8ab0c209415c29080fb159fa8e394df91b4a3150bdae273a3'),
        ('guard_agent_call_evidence()', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         '721c70f467cf49088373ed7dc06cca3d2cc7529702cf90894ac32aed87a8b269'),
        ('guard_agent_task_user_changes()', 'everydayai', '{everydayai=X/everydayai,everydayai_owner=X/everydayai}',
         'd33d471ee3d2db6f21b7dbf1b9f056bfa132aaa90e967ad4440b4cbcf794aad9'),
        ('load_agent_image_continuation(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         '586c8e77f920dcd4c92ab76495e172d528be8fc49fbb56eceafe81d495edfcf5'),
        ('load_agent_receipt_continuation(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         'e9579c477a01d16ebe245b376e244b5dbe49012279e31791c2e1c7de6bf83d23'),
        ('read_agent_content_followup(uuid,uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         'c4b7c77b6622cb0e95ed92abafbe07ec270be66f76f113896daabb4410128221'),
        ('read_agent_request_context(uuid,uuid)', 'everydayai', '{everydayai=X/everydayai}',
         '55208f4f2395ba442810e200a3348f7796cac2d1487a24953e88f51c6aa52785')
        ), actual AS (
            SELECT oid::regprocedure::text AS signature, pg_get_userbyid(proowner)::text AS owner_name,
                   proacl::text AS acl, encode(sha256(convert_to(pg_get_functiondef(oid),'UTF8')),'hex') AS digest
              FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN (
        'adopt_agent_task_followup',
        'agent_media_decision_items',
        'agent_task_call_shape',
        'agent_task_direct_extension_valid',
        'agent_task_direct_records_valid',
        'agent_task_video_rejection_verified',
        'apply_agent_image_continuation',
        'apply_agent_receipt_continuation',
        'guard_agent_call_evidence',
        'guard_agent_task_user_changes',
        'load_agent_image_continuation',
        'load_agent_receipt_continuation',
        'read_agent_content_followup',
        'read_agent_request_context'
            )
        )
        SELECT FROM expected FULL JOIN actual USING (signature, owner_name, acl, digest)
         WHERE expected.signature IS NULL OR actual.signature IS NULL
    ) THEN RAISE EXCEPTION '407_PROTECTED_FUNCTION_DRIFT'; END IF;

    -- Bind every non-internal trigger on both tables to its exact DDL and enabled mode.
    IF EXISTS (
        WITH expected(trigger_name, mode, digest) AS (VALUES
        ('agent_task_checkpoint_consistency', 'O', 'e9d433cd36025a2f82bdcdf1c18c678457e2e4fcfc4843faba8cc4be5346388f'),
        ('agent_task_closed_image_events', 'O', '2b43a8e5dbdb9730402fbd95dc763c0b142e453fbcc41cc85fb269b7f1ace851'),
        ('agent_task_direct_image_reuse_guard', 'O', 'd17efdcc979daade30a1fdefe07a2e7aae1f022c23aaf67cc72977955a7639f0'),
        ('agent_task_execution_policy_guard', 'O', 'a0ae8924a644b333593c514578cc353253883b5b9fd02c14aeab738f2477c052'),
        ('agent_task_image_reuse_guard', 'O', '5fe43e8218feaa0bb317867358b3b451b49251d75e48fe9f082955c1cea7355b'),
        ('agent_task_owner_marker', 'O', '8526b1c559d1159673318cde494d129bd74dab63eb82ffe9cb7f57f9bbef9d1f'),
        ('agent_task_receipt_wait', 'O', 'f0a65cc9bd84ad71b0e708be00bba439d934992abc64aa590b4e42910aa004ce'),
        ('agent_task_requirement_revision_guard', 'O', '045adb5ce9bd30832590a878bde30bf06130ee06dc766c4d00d85436429aef46'),
        ('agent_task_saved_plan_source_guard', 'O', 'f76c07c9921ebbaee5516ac38ad56e98e5592da43e7c53c524a954835a71150d'),
        ('agent_task_state_consistency', 'O', '1cbde79d1353b434d89176da7db70227ff6552b64d2cc6f43e8eabc73d177c55'),
        ('agent_task_user_changes_guard', 'O', '92fabe68679d3db09a244df8d08e4a730ca2e67c25656235b4ce63c5662bf953'),
        ('agent_task_video_wait', 'O', 'ee5254e0072afd1e966d7c0e43fd6aaa18b3be0684e2139f72b063c52f4733de'),
        ('mcp_operation_guard', 'O', '8894872ee3a7e30caa0eb3e810e3dbca9cc197e4aadf585c4128d6eea1119144'),
        ('task_evidence_guard', 'O', '2b003719dc86290f0cd8cdebb41f3946166e3f943ab08e4dbdb089a0bd96c740'),
        ('task_image_evidence_guard', 'O', 'c762773e5d9e5a801e68b61287adf9a4999b78e92ab5dd04cf13920e688129bd')
        ), actual AS (
            SELECT tgname::text AS trigger_name, tgenabled::text AS mode,
                   encode(sha256(convert_to(pg_get_triggerdef(oid),'UTF8')),'hex') AS digest
              FROM pg_trigger
             WHERE NOT tgisinternal AND tgrelid IN (
                'public.conversation_turn_checkpoints'::regclass, 'public.agent_task_states'::regclass)
        )
        SELECT FROM expected FULL JOIN actual USING (trigger_name, mode, digest)
         WHERE expected.trigger_name IS NULL OR actual.trigger_name IS NULL
    ) THEN RAISE EXCEPTION '407_PROTECTED_TRIGGER_DRIFT'; END IF;
END $verify$;
