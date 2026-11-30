-- Admit versioned content blocks through the existing content object boundary.
-- Ownership, optimistic revisions, media approval and operation proofs are unchanged.
SET LOCAL ROLE everydayai;
DO $migration$
DECLARE signature text; definition text;
BEGIN
 FOREACH signature IN ARRAY ARRAY[
  'public.agent_task_content_record_projection(jsonb)',
  'public.read_agent_content_followup(uuid,uuid,uuid)',
  'public.agent_task_direct_records_valid(jsonb)',
  'public.agent_media_decision_items(jsonb,jsonb,text)',
  'public.agent_media_slot_proof_valid(jsonb,jsonb,jsonb)',
  'public.adopt_agent_task_followup(uuid,uuid,uuid,bigint,text,jsonb,jsonb)'] LOOP
  definition := pg_get_functiondef(signature::regprocedure);
  IF strpos(definition,$old$->'validations' ?| ARRAY['content.object.v2','content.object.v3']$old$)=0 THEN
   RAISE EXCEPTION 'Unexpected content object admission definition: %',signature;
  END IF;
  EXECUTE replace(definition,$old$->'validations' ?| ARRAY['content.object.v2','content.object.v3']$old$,$new$->'validations' @> '["content.object.v2"]'::jsonb$new$);
 END LOOP;
END $migration$;
RESET ROLE;
