-- 402: stop all old outbox consumers before applying. Never mix worker versions.
SET LOCAL ROLE everydayai;
ALTER TABLE public.conversation_deliveries ADD COLUMN delivery_evidence jsonb;
ALTER TABLE public.scheduled_task_deliveries ADD COLUMN delivery_evidence jsonb;

CREATE FUNCTION public.delivery_item_evidence(
    p_stream text, p_delivery_id uuid, p_lease_token uuid,
    p_target_context jsonb, p_source_version text, p_items jsonb,
    p_item_key text, p_state text, p_reservation_token uuid
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog,public
AS $evidence$
DECLARE
    d record;
    evidence jsonb;
    accepted jsonb;
    reservation uuid;
    terminal boolean;
BEGIN
    IF p_stream IS NULL OR p_stream NOT IN ('conversation','scheduled')
       OR p_delivery_id IS NULL OR p_lease_token IS NULL
       OR jsonb_typeof(p_target_context) IS DISTINCT FROM 'object'
       OR nullif(btrim(p_source_version),'') IS NULL
       OR nullif(btrim(p_item_key),'') IS NULL
       OR jsonb_typeof(p_items) IS DISTINCT FROM 'array'
       OR p_state IS NULL OR p_state NOT IN ('reserved','accepted','unknown','rejected','retryable')
       OR (p_state = 'reserved') <> (p_reservation_token IS NULL) THEN
        RETURN jsonb_build_object('outcome','invalid');
    END IF;
    IF NOT (p_items ? p_item_key)
       OR EXISTS (SELECT FROM jsonb_array_elements(p_items) AS t(k)
                  WHERE jsonb_typeof(k) <> 'string' OR btrim(k #>> '{}') = '')
       OR jsonb_array_length(p_items) <> (SELECT count(DISTINCT k) FROM jsonb_array_elements(p_items) t(k)) THEN
        RETURN jsonb_build_object('outcome','invalid');
    END IF;
    IF p_stream = 'conversation' THEN
        SELECT * INTO d FROM public.conversation_deliveries WHERE id=p_delivery_id FOR UPDATE;
    ELSE
        SELECT * INTO d FROM public.scheduled_task_deliveries WHERE id=p_delivery_id
          AND target_context->>'type' IS DISTINCT FROM 'web' FOR UPDATE;
    END IF;
    IF NOT FOUND OR d.status <> 'delivering' OR d.lease_token IS DISTINCT FROM p_lease_token
       OR d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    evidence := d.delivery_evidence;
    IF d.target_context IS DISTINCT FROM p_target_context OR evidence IS NULL OR
       (evidence <> '{}' AND (evidence->'target' IS DISTINCT FROM p_target_context
        OR evidence->>'source_version' IS DISTINCT FROM p_source_version
        OR evidence->'items' IS DISTINCT FROM p_items)) THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    accepted := coalesce(evidence->'accepted','[]'::jsonb);
    IF p_state = 'reserved' THEN
        IF accepted ? p_item_key THEN
            RETURN jsonb_build_object('outcome','accepted');
        END IF;
        IF evidence->>'state' IN ('reserved','unknown','rejected') THEN
            RETURN jsonb_build_object('outcome','conflict');
        END IF;
        reservation := gen_random_uuid();
        evidence := jsonb_build_object(
            'target',p_target_context,'source_version',p_source_version,'items',p_items,
            'accepted',accepted,'item_key',p_item_key,'reservation_token',reservation,
            'state','reserved','reserved_at',clock_timestamp());
    ELSE
        IF evidence->>'state' IS DISTINCT FROM 'reserved'
           OR evidence->>'item_key' IS DISTINCT FROM p_item_key
           OR evidence->>'reservation_token' IS DISTINCT FROM p_reservation_token::text THEN
            RETURN jsonb_build_object('outcome','conflict');
        END IF;
        IF p_state = 'accepted' THEN
            accepted := accepted || to_jsonb(p_item_key);
        END IF;
        evidence := evidence || jsonb_build_object(
            'state',p_state,'accepted',accepted,'recorded_at',clock_timestamp());
    END IF;
    terminal := p_state IN ('unknown','rejected');
    IF p_stream = 'conversation' THEN
        UPDATE public.conversation_deliveries SET delivery_evidence=evidence,
            delivered_items=accepted, updated_at=clock_timestamp(),
            status=CASE WHEN terminal THEN 'dead' ELSE status END,
            lease_token=CASE WHEN NOT terminal THEN lease_token END,
            lease_expires_at=CASE WHEN NOT terminal THEN lease_expires_at END
         WHERE id=p_delivery_id;
    ELSE
        UPDATE public.scheduled_task_deliveries SET delivery_evidence=evidence,
            updated_at=clock_timestamp(), status=CASE WHEN terminal THEN 'dead' ELSE status END,
            lease_token=CASE WHEN NOT terminal THEN lease_token END,
            lease_expires_at=CASE WHEN NOT terminal THEN lease_expires_at END
         WHERE id=p_delivery_id;
        IF terminal THEN
            PERFORM public.refresh_scheduled_task_run_push_status(d.run_id);
        END IF;
    END IF;
    RETURN jsonb_build_object('outcome',p_state,'reservation_token',reservation);
END;
$evidence$;
REVOKE ALL ON FUNCTION public.delivery_item_evidence(text,uuid,uuid,jsonb,text,jsonb,text,text,uuid) FROM PUBLIC;
DO $guard$
DECLARE target record;
BEGIN
    FOR target IN SELECT * FROM (VALUES
        ('public.refresh_scheduled_task_run_push_status(uuid)'::regprocedure,'a48ebfb3387c8108aef7d2331c259676'),
        ('public.claim_conversation_delivery(integer, integer)'::regprocedure,'d175a5146273a197aaaaccf37f083427'),
        ('public.claim_scheduled_task_delivery(integer, integer)'::regprocedure,'ea03b5b0dc4ea93f8c87bda84c2a158c'),
        ('public.renew_conversation_delivery(uuid, uuid, integer, jsonb)'::regprocedure,'d6dfb2501101ea285c60cfa12fcbda06'),
        ('public.complete_conversation_delivery(uuid, uuid, jsonb)'::regprocedure,'f4672a720e374bc42fd8f790e3f5fd7b'),
        ('public.fail_conversation_delivery(uuid, uuid, text, jsonb, integer)'::regprocedure,'67c3f52c2674a082e6e8b1338ab0d277'),
        ('public.complete_scheduled_task_delivery(uuid, uuid)'::regprocedure,'b3bb0adbad7ab74d05a54b5a98c93dff'),
        ('public.fail_scheduled_task_delivery(uuid, uuid, text, integer)'::regprocedure,'3cec94713c87fe81889fa63dcd362c40'),
        ('public.save_scheduled_web_delivery(uuid,uuid)'::regprocedure,'4f8b09281743a1ad749a4abec5859937')
    ) AS expected(signature,body_hash)
    LOOP
        IF NOT EXISTS (SELECT FROM pg_proc WHERE oid=target.signature AND NOT prosecdef
                        AND pg_get_userbyid(proowner)='everydayai'
                        AND proconfig=ARRAY['search_path=public']
                        AND md5(prosrc)=target.body_hash) THEN
            RAISE EXCEPTION 'DELIVERY_EVIDENCE_UNREVIEWED_FUNCTION: %', target.signature;
        END IF;
    END LOOP;
END $guard$;
CREATE OR REPLACE FUNCTION public.save_scheduled_web_delivery(p_delivery_id uuid, p_lease_token uuid) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE d scheduled_task_deliveries%ROWTYPE; c conversations%ROWTYPE; inserted UUID;
BEGIN
 SELECT * INTO d FROM scheduled_task_deliveries WHERE id=p_delivery_id FOR UPDATE;
 IF NOT FOUND OR d.status <> 'delivering' OR d.lease_token IS DISTINCT FROM p_lease_token
    OR p_lease_token IS NULL OR d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp() THEN
  RETURN jsonb_build_object('outcome','ownership_lost');
 END IF;
 IF d.target_context->>'type' IS DISTINCT FROM 'web' THEN
  RAISE EXCEPTION 'SCHEDULED_WEB_TARGET_INVALID';
 END IF;
 -- Recheck ownership at delivery time. No fallback into another conversation.
 SELECT * INTO c FROM conversations
 WHERE id=(d.target_context->>'conversation_id')::uuid AND org_id=d.org_id
 AND user_id=(d.target_context->>'user_id')::uuid FOR UPDATE;
 IF NOT FOUND THEN RETURN jsonb_build_object('outcome','conversation_unavailable'); END IF;
 IF NOT EXISTS (SELECT 1 FROM org_members WHERE org_id=d.org_id AND user_id=c.user_id AND status='active') THEN
  RETURN jsonb_build_object('outcome','membership_unavailable');
 END IF;
 IF d.lease_expires_at <= clock_timestamp() THEN
  RETURN jsonb_build_object('outcome','ownership_lost');
 END IF;
 INSERT INTO messages(id,conversation_id,org_id,role,content,status)
 VALUES(d.id,c.id,d.org_id,'assistant',d.payload->'content','completed')
 ON CONFLICT(id) DO NOTHING RETURNING id INTO inserted;
 IF inserted IS NULL AND NOT EXISTS (SELECT 1 FROM messages WHERE id=d.id AND conversation_id=c.id AND org_id=d.org_id
      AND role='assistant' AND status='completed' AND content::jsonb = (d.payload->'content') FOR UPDATE) THEN
  RAISE EXCEPTION 'SCHEDULED_WEB_MESSAGE_CONFLICT';
 END IF;
 IF inserted IS NOT NULL THEN
  UPDATE conversations SET last_message_preview=LEFT(d.payload->>'text',100),
   message_count=COALESCE(message_count,0)+1, updated_at=NOW() WHERE id=c.id;
 END IF;
 UPDATE scheduled_task_runs SET result_message_id=d.id WHERE id=d.run_id AND org_id=d.org_id;
 -- A blocked insert or run update must not commit after expiry.
 IF d.lease_expires_at <= clock_timestamp() THEN
  RAISE EXCEPTION 'SCHEDULED_WEB_LEASE_EXPIRED';
 END IF;
 RETURN jsonb_build_object('outcome',CASE WHEN inserted IS NULL THEN 'existing' ELSE 'saved' END,
                          'message_id',d.id,'conversation_id',c.id);
END $$;
CREATE OR REPLACE FUNCTION public.refresh_scheduled_task_run_push_status(p_run_id uuid) RETURNS text
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_total INTEGER;
    v_pending INTEGER;
    v_delivered INTEGER;
    v_dead INTEGER;
    v_status TEXT;
BEGIN
    PERFORM 1 FROM scheduled_task_runs WHERE id=p_run_id FOR UPDATE;
    SELECT
        COUNT(*),
        COUNT(*) FILTER (WHERE status IN ('pending', 'delivering')),
        COUNT(*) FILTER (WHERE status = 'delivered'),
        COUNT(*) FILTER (WHERE status = 'dead')
      INTO v_total, v_pending, v_delivered, v_dead
      FROM scheduled_task_deliveries
     WHERE run_id = p_run_id
       AND delivery_kind = 'result';

    v_status := CASE
        WHEN v_total = 0 THEN 'skipped'
        WHEN EXISTS (SELECT FROM scheduled_task_deliveries
                       WHERE run_id=p_run_id AND delivery_kind='result'
                         AND delivery_evidence->>'state'='unknown') THEN 'unknown'
        WHEN v_pending > 0 AND v_delivered = 0 THEN 'queued'
        WHEN v_pending > 0 THEN 'retrying'
        WHEN v_dead = 0 THEN 'pushed'
        WHEN EXISTS (SELECT FROM scheduled_task_deliveries
                       WHERE run_id=p_run_id AND delivery_kind='result' AND status='dead'
                         AND jsonb_array_length(delivery_evidence->'accepted')>0) THEN 'partial'
        WHEN v_delivered = 0 THEN 'push_failed'
        ELSE 'partial'
    END;

    UPDATE scheduled_task_runs
       SET push_status = v_status
     WHERE id = p_run_id;
    RETURN v_status;
END;
$$;
CREATE OR REPLACE FUNCTION public.claim_conversation_delivery(p_lease_seconds integer DEFAULT 60, p_max_attempts integer DEFAULT 8) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery conversation_deliveries%ROWTYPE;
    v_token UUID;
    changed record;
    fully_accepted boolean;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 15 AND 300 OR p_max_attempts IS NULL OR p_max_attempts < 1 THEN
        RAISE EXCEPTION 'DELIVERY_CLAIM_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;

    -- Lock only a bounded batch, skipping in-flight targets and busy aggregate rows.
    -- Classify unknown before max-attempt exhaustion, including old untracked attempts.
    FOR changed IN
        SELECT d.* FROM conversation_deliveries AS d
         WHERE (d.status='pending' OR (d.status='delivering' AND
                    (d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp())))
           AND (((
                (d.delivery_evidence IS NULL AND (d.attempt_count > 0 OR d.status='delivering' OR d.delivered_items <> '[]'))
                OR coalesce(d.delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
                OR (d.status='delivering' AND d.attempt_count >= p_max_attempts))
         ORDER BY d.created_at,d.id LIMIT 32 FOR UPDATE OF d SKIP LOCKED
    LOOP
        -- The lease can expire between the last accepted item and completion.
        -- Finalize only the same target and its entire nonempty dispatch manifest.
        fully_accepted := (changed.status='delivering' AND changed.channel='wecom' AND changed.delivery_evidence->>'state'='accepted'
             AND changed.delivery_evidence->'target'=changed.target_context
             AND nullif(btrim(changed.delivery_evidence->>'source_version'),'') IS NOT NULL
             AND jsonb_typeof(changed.delivery_evidence->'items')='array'
             AND changed.delivery_evidence->'items'<>'[]'
             AND jsonb_typeof(changed.delivery_evidence->'accepted')='array'
             AND changed.delivery_evidence->'accepted' @> (changed.delivery_evidence->'items')
             AND changed.delivery_evidence->'items' @> (changed.delivery_evidence->'accepted')
             AND changed.delivered_items @> (changed.delivery_evidence->'items')
             AND changed.delivery_evidence->'items' @> changed.delivered_items) IS TRUE;
        UPDATE conversation_deliveries AS d
           SET status=CASE WHEN fully_accepted THEN 'delivered' ELSE 'dead' END,
               delivered_at=CASE WHEN fully_accepted THEN clock_timestamp() ELSE d.delivered_at END,
               last_error=CASE WHEN fully_accepted THEN NULL ELSE d.last_error END,
               lease_token=NULL, lease_expires_at=NULL,
               updated_at=clock_timestamp(),
               delivery_evidence=CASE WHEN ((
                (d.delivery_evidence IS NULL AND (d.attempt_count > 0 OR d.status='delivering' OR d.delivered_items <> '[]'))
                OR coalesce(d.delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
                   THEN coalesce(d.delivery_evidence,'{}'::jsonb)
                       || jsonb_build_object('state','unknown','recorded_at',clock_timestamp())
                   ELSE d.delivery_evidence END
         WHERE d.id=changed.id AND d.status=changed.status
           AND d.lease_token IS NOT DISTINCT FROM changed.lease_token
           AND (d.status='pending' OR (d.status='delivering' AND
                (d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp())));
    END LOOP;

    SELECT * INTO v_delivery
      FROM conversation_deliveries
     WHERE (
            status = 'pending'
            OR (
                status = 'delivering'
                AND lease_expires_at IS NOT NULL
                AND lease_expires_at <= clock_timestamp()
            )
       )
       AND NOT ((TRUE) AND
           ((delivery_evidence IS NULL AND (attempt_count > 0 OR status = 'delivering' OR delivered_items <> '[]')) OR coalesce(delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
       AND next_attempt_at <= clock_timestamp()
       AND attempt_count < p_max_attempts
     ORDER BY next_attempt_at, created_at, id
     FOR UPDATE SKIP LOCKED
     LIMIT 1;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('outcome', 'empty');
    END IF;

    v_token := uuid_generate_v4();
    UPDATE conversation_deliveries
       SET status = 'delivering',
           delivery_evidence = coalesce(delivery_evidence, '{}'::jsonb),
           attempt_count = attempt_count + 1,
           lease_token = v_token,
           lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
           updated_at = clock_timestamp()
     WHERE id = v_delivery.id
     RETURNING * INTO v_delivery;

    RETURN jsonb_build_object(
        'outcome', 'claimed',
        'delivery_evidence', v_delivery.delivery_evidence,
        'delivery_id', v_delivery.id,
        'task_id', v_delivery.task_id,
        'channel', v_delivery.channel,
        'delivery_kind', v_delivery.delivery_kind,
        'target_context', v_delivery.target_context,
        'attempt_count', v_delivery.attempt_count,
        'delivered_items', v_delivery.delivered_items,
        'lease_token', v_token
    );
END;
$$;
CREATE OR REPLACE FUNCTION public.claim_scheduled_task_delivery(p_lease_seconds integer DEFAULT 120, p_max_attempts integer DEFAULT 8) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery scheduled_task_deliveries%ROWTYPE;
    v_token UUID;
    changed record;
    fully_accepted boolean;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 15 AND 300 OR p_max_attempts IS NULL OR p_max_attempts < 1 THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_CLAIM_ARGUMENT_INVALID'
            USING ERRCODE = '22023';
    END IF;

    -- Lock only a bounded batch, skipping in-flight targets and busy aggregate rows.
    -- Classify unknown before max-attempt exhaustion, including old untracked attempts.
    FOR changed IN
        SELECT d.* FROM scheduled_task_deliveries AS d JOIN scheduled_task_runs AS r ON r.id=d.run_id
         WHERE (d.status='pending' OR (d.status='delivering' AND
                    (d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp())))
           AND ((d.target_context->>'type' IS DISTINCT FROM 'web' AND (
                (d.delivery_evidence IS NULL AND (d.attempt_count > 0 OR d.status='delivering'))
                OR coalesce(d.delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
                OR (d.status='delivering' AND d.attempt_count >= p_max_attempts))
         ORDER BY d.created_at,d.id LIMIT 32 FOR UPDATE OF d,r SKIP LOCKED
    LOOP
        -- The lease can expire between the last accepted item and completion.
        -- Finalize only the same target and its entire nonempty dispatch manifest.
        fully_accepted := (changed.status='delivering' AND changed.target_context->>'type' IS DISTINCT FROM 'web' AND changed.delivery_evidence->>'state'='accepted'
             AND changed.delivery_evidence->'target'=changed.target_context
             AND nullif(btrim(changed.delivery_evidence->>'source_version'),'') IS NOT NULL
             AND jsonb_typeof(changed.delivery_evidence->'items')='array'
             AND changed.delivery_evidence->'items'<>'[]'
             AND jsonb_typeof(changed.delivery_evidence->'accepted')='array'
             AND changed.delivery_evidence->'accepted' @> (changed.delivery_evidence->'items')
             AND changed.delivery_evidence->'items' @> (changed.delivery_evidence->'accepted')) IS TRUE;
        UPDATE scheduled_task_deliveries AS d
           SET status=CASE WHEN fully_accepted THEN 'delivered' ELSE 'dead' END,
               delivered_at=CASE WHEN fully_accepted THEN clock_timestamp() ELSE d.delivered_at END,
               last_error=CASE WHEN fully_accepted THEN NULL ELSE d.last_error END,
               lease_token=NULL, lease_expires_at=NULL,
               updated_at=clock_timestamp(),
               delivery_evidence=CASE WHEN (d.target_context->>'type' IS DISTINCT FROM 'web' AND (
                (d.delivery_evidence IS NULL AND (d.attempt_count > 0 OR d.status='delivering'))
                OR coalesce(d.delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
                   THEN coalesce(d.delivery_evidence,'{}'::jsonb)
                       || jsonb_build_object('state','unknown','recorded_at',clock_timestamp())
                   ELSE d.delivery_evidence END
         WHERE d.id=changed.id AND d.status=changed.status
           AND d.lease_token IS NOT DISTINCT FROM changed.lease_token
           AND (d.status='pending' OR (d.status='delivering' AND
                (d.lease_expires_at IS NULL OR d.lease_expires_at <= clock_timestamp())));
        PERFORM refresh_scheduled_task_run_push_status(changed.run_id);
    END LOOP;

    SELECT * INTO v_delivery
      FROM scheduled_task_deliveries
     WHERE (
            status = 'pending'
            OR (status = 'delivering' AND lease_expires_at <= clock_timestamp())
       )
       AND NOT ((target_context->>'type' IS DISTINCT FROM 'web') AND
           ((delivery_evidence IS NULL AND (attempt_count > 0 OR status = 'delivering')) OR coalesce(delivery_evidence->>'state','') IN ('reserved','unknown','rejected')))
       AND next_attempt_at <= clock_timestamp()
       AND attempt_count < p_max_attempts
     ORDER BY next_attempt_at, created_at, id
     FOR UPDATE SKIP LOCKED
     LIMIT 1;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('outcome', 'empty');
    END IF;

    v_token := gen_random_uuid();
    UPDATE scheduled_task_deliveries
       SET status = 'delivering',
           delivery_evidence = coalesce(delivery_evidence, '{}'::jsonb),
           attempt_count = attempt_count + 1,
           lease_token = v_token,
           lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
           updated_at = clock_timestamp()
     WHERE id = v_delivery.id
     RETURNING * INTO v_delivery;

    RETURN jsonb_build_object(
        'outcome', 'claimed',
        'delivery_evidence', v_delivery.delivery_evidence,
        'delivery_id', v_delivery.id,
        'run_id', v_delivery.run_id,
        'delivery_kind', v_delivery.delivery_kind,
        'lease_token', v_token,
        'org_id', v_delivery.org_id,
        'target_context', v_delivery.target_context,
        'payload', v_delivery.payload
    );
END;
$$;
CREATE OR REPLACE FUNCTION public.renew_conversation_delivery(p_delivery_id uuid, p_lease_token uuid, p_lease_seconds integer DEFAULT 60, p_delivered_items jsonb DEFAULT NULL::jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery conversation_deliveries%ROWTYPE;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 15 AND 300
       OR (
           p_delivered_items IS NOT NULL
           AND jsonb_typeof(p_delivered_items) <> 'array'
       ) THEN
        RAISE EXCEPTION 'DELIVERY_RENEW_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;

    SELECT * INTO v_delivery
      FROM conversation_deliveries
     WHERE id = p_delivery_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF p_lease_token IS NULL OR v_delivery.lease_expires_at IS NULL
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    IF (v_delivery.delivery_evidence IS NULL
       OR (p_delivered_items IS NOT NULL AND NOT (p_delivered_items @> v_delivery.delivered_items AND p_delivered_items <@ v_delivery.delivered_items AND jsonb_array_length(p_delivered_items)=jsonb_array_length(v_delivery.delivered_items)))) THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;
    IF v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome', 'lease_expired');
    END IF;

    UPDATE conversation_deliveries
       SET lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
           delivered_items = COALESCE(p_delivered_items, delivered_items),
           updated_at = clock_timestamp()
     WHERE id = p_delivery_id;
    RETURN jsonb_build_object('outcome', 'renewed');
END;
$$;
CREATE OR REPLACE FUNCTION public.complete_conversation_delivery(p_delivery_id uuid, p_lease_token uuid, p_delivered_items jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery conversation_deliveries%ROWTYPE;
BEGIN
    IF p_delivered_items IS NULL
       OR jsonb_typeof(p_delivered_items) <> 'array' THEN
        RAISE EXCEPTION 'DELIVERY_COMPLETE_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_delivery
      FROM conversation_deliveries
     WHERE id = p_delivery_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF v_delivery.status = 'delivered' THEN
        RETURN jsonb_build_object('outcome', 'already_delivered');
    END IF;
    IF p_lease_token IS NULL OR v_delivery.lease_expires_at IS NULL
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    IF (v_delivery.delivery_evidence IS NULL
       OR v_delivery.delivery_evidence->>'state' = 'reserved'
       OR v_delivery.delivery_evidence->>'state' IS DISTINCT FROM 'accepted'
       OR NOT (v_delivery.delivery_evidence->'accepted' @> (v_delivery.delivery_evidence->'items'))
       OR (p_delivered_items IS NOT NULL AND NOT (p_delivered_items @> v_delivery.delivered_items AND p_delivered_items <@ v_delivery.delivered_items AND jsonb_array_length(p_delivered_items)=jsonb_array_length(v_delivery.delivered_items)))) THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    UPDATE conversation_deliveries
       SET status = 'delivered',
           delivered_items = p_delivered_items,
           delivered_at = clock_timestamp(),
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = NULL,
           updated_at = clock_timestamp()
     WHERE id = p_delivery_id;
    RETURN jsonb_build_object('outcome', 'delivered');
END;
$$;
CREATE OR REPLACE FUNCTION public.fail_conversation_delivery(p_delivery_id uuid, p_lease_token uuid, p_error text, p_delivered_items jsonb, p_max_attempts integer DEFAULT 8) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery conversation_deliveries%ROWTYPE;
    v_dead BOOLEAN;
    v_delay_seconds INTEGER;
BEGIN
    IF p_max_attempts IS NULL OR p_max_attempts < 1
       OR p_error IS NULL
       OR p_delivered_items IS NULL
       OR jsonb_typeof(p_delivered_items) <> 'array' THEN
        RAISE EXCEPTION 'DELIVERY_FAIL_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_delivery
      FROM conversation_deliveries
     WHERE id = p_delivery_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF p_lease_token IS NULL OR v_delivery.lease_expires_at IS NULL
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    IF (v_delivery.delivery_evidence IS NULL
       OR v_delivery.delivery_evidence->>'state' = 'reserved'
       OR (p_delivered_items IS NOT NULL AND NOT (p_delivered_items @> v_delivery.delivered_items AND p_delivered_items <@ v_delivery.delivered_items AND jsonb_array_length(p_delivered_items)=jsonb_array_length(v_delivery.delivered_items)))) THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    v_dead := v_delivery.attempt_count >= p_max_attempts;
    v_delay_seconds := LEAST(
        900,
        5 * CAST(POWER(2, GREATEST(v_delivery.attempt_count - 1, 0)) AS INTEGER)
    );
    UPDATE conversation_deliveries
       SET status = CASE WHEN v_dead THEN 'dead' ELSE 'pending' END,
           delivered_items = p_delivered_items,
           next_attempt_at = CASE
               WHEN v_dead THEN next_attempt_at
               ELSE clock_timestamp() + make_interval(secs => v_delay_seconds)
           END,
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = LEFT(p_error, 2000),
           updated_at = clock_timestamp()
     WHERE id = p_delivery_id;
    RETURN jsonb_build_object(
        'outcome', CASE WHEN v_dead THEN 'dead' ELSE 'retry_scheduled' END,
        'retry_seconds', CASE WHEN v_dead THEN NULL ELSE v_delay_seconds END
    );
END;
$$;
CREATE OR REPLACE FUNCTION public.complete_scheduled_task_delivery(p_delivery_id uuid, p_lease_token uuid) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery scheduled_task_deliveries%ROWTYPE;
    v_push_status TEXT;
BEGIN
    SELECT * INTO v_delivery FROM scheduled_task_deliveries
     WHERE id = p_delivery_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF v_delivery.status = 'delivered' THEN
        RETURN jsonb_build_object('outcome', 'already_delivered');
    END IF;
    IF p_lease_token IS NULL OR v_delivery.lease_expires_at IS NULL
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    IF v_delivery.target_context->>'type' IS DISTINCT FROM 'web' AND (v_delivery.delivery_evidence IS NULL
       OR v_delivery.delivery_evidence->>'state' = 'reserved'
       OR v_delivery.delivery_evidence->>'state' IS DISTINCT FROM 'accepted'
       OR NOT (v_delivery.delivery_evidence->'accepted' @> (v_delivery.delivery_evidence->'items'))) THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    UPDATE scheduled_task_deliveries
       SET status = 'delivered', delivered_at = clock_timestamp(),
           lease_token = NULL, lease_expires_at = NULL, last_error = NULL,
           updated_at = clock_timestamp()
     WHERE id = p_delivery_id;
    v_push_status := refresh_scheduled_task_run_push_status(v_delivery.run_id);
    RETURN jsonb_build_object('outcome', 'delivered', 'push_status', v_push_status);
END;
$$;
CREATE OR REPLACE FUNCTION public.fail_scheduled_task_delivery(p_delivery_id uuid, p_lease_token uuid, p_error text, p_max_attempts integer DEFAULT 8) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
    v_delivery scheduled_task_deliveries%ROWTYPE;
    v_dead BOOLEAN;
    v_delay_seconds INTEGER;
    v_push_status TEXT;
BEGIN
    IF p_max_attempts IS NULL OR p_max_attempts < 1 OR COALESCE(p_error, '') = '' THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_FAIL_ARGUMENT_INVALID'
            USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_delivery FROM scheduled_task_deliveries
     WHERE id = p_delivery_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF p_lease_token IS NULL OR v_delivery.lease_expires_at IS NULL
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome','ownership_lost');
    END IF;
    IF v_delivery.target_context->>'type' IS DISTINCT FROM 'web' AND (v_delivery.delivery_evidence IS NULL
       OR v_delivery.delivery_evidence->>'state' = 'reserved') THEN
        RETURN jsonb_build_object('outcome','conflict');
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    v_dead := v_delivery.attempt_count >= p_max_attempts;
    v_delay_seconds := LEAST(
        900,
        5 * CAST(POWER(2, GREATEST(v_delivery.attempt_count - 1, 0)) AS INTEGER)
    );
    UPDATE scheduled_task_deliveries
       SET status = CASE WHEN v_dead THEN 'dead' ELSE 'pending' END,
           next_attempt_at = CASE
               WHEN v_dead THEN next_attempt_at
               ELSE clock_timestamp() + make_interval(secs => v_delay_seconds)
           END,
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = LEFT(p_error, 2000),
           updated_at = clock_timestamp()
     WHERE id = p_delivery_id;
    v_push_status := refresh_scheduled_task_run_push_status(v_delivery.run_id);
    RETURN jsonb_build_object(
        'outcome', CASE WHEN v_dead THEN 'dead' ELSE 'retry_scheduled' END,
        'retry_seconds', CASE WHEN v_dead THEN NULL ELSE v_delay_seconds END,
        'push_status', v_push_status
    );
END;
$$;
DO $guard$
DECLARE target record;
BEGIN
    FOR target IN SELECT * FROM (VALUES
        ('public.refresh_scheduled_task_run_push_status(uuid)'::regprocedure,'f552a109c724f59e39f53fcb3c033596'),
        ('public.claim_conversation_delivery(integer, integer)'::regprocedure,'2f15c69e029217970a6f8abfb69b7920'),
        ('public.claim_scheduled_task_delivery(integer, integer)'::regprocedure,'2556b8d97077109050eac649aaab223f'),
        ('public.renew_conversation_delivery(uuid, uuid, integer, jsonb)'::regprocedure,'505363af71a979d338fc8a4d62963ee0'),
        ('public.complete_conversation_delivery(uuid, uuid, jsonb)'::regprocedure,'92cb12a65d8e118b82a3fcda532a4aab'),
        ('public.fail_conversation_delivery(uuid, uuid, text, jsonb, integer)'::regprocedure,'9ecf3ad3d4502c0b8905bdbaa273c96d'),
        ('public.complete_scheduled_task_delivery(uuid, uuid)'::regprocedure,'f804c312b2a0711ea820b6250b09ca22'),
        ('public.fail_scheduled_task_delivery(uuid, uuid, text, integer)'::regprocedure,'aaf0621c56aa7e6673225d6896cf73f1'),
        ('public.save_scheduled_web_delivery(uuid,uuid)'::regprocedure,'4eeb6d4dd9b0efc4dc7a4b95b5fa84a1')
    ) AS expected(signature,body_hash)
    LOOP
        IF NOT EXISTS (SELECT FROM pg_proc WHERE oid=target.signature AND NOT prosecdef
                        AND pg_get_userbyid(proowner)='everydayai'
                        AND proconfig=ARRAY['search_path=public']
                        AND md5(prosrc)=target.body_hash) THEN
            RAISE EXCEPTION 'DELIVERY_EVIDENCE_UNREVIEWED_FUNCTION: %', target.signature;
        END IF;
    END LOOP;
END $guard$;
RESET ROLE;
