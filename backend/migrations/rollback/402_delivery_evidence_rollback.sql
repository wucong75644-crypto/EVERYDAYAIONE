-- Never discard unverified facts or allow an old worker to replay an open delivery.
SET LOCAL ROLE everydayai;
ALTER TABLE public.conversation_deliveries ADD CONSTRAINT conversation_deliveries_rollback_402
    CHECK ((status <> 'delivering'
           AND NOT (status='pending' AND channel='wecom' AND delivery_evidence IS NULL
                    AND (attempt_count > 0 OR delivered_items <> '[]'))
           AND (delivery_evidence IS NULL OR delivery_evidence='{}' OR
                (status='delivered' AND channel='wecom' AND
             delivery_evidence->>'state'='accepted'
             AND delivery_evidence->'target'=target_context
             AND nullif(btrim(delivery_evidence->>'source_version'),'') IS NOT NULL
             AND jsonb_typeof(delivery_evidence->'items')='array'
             AND delivery_evidence->'items'<>'[]'
             AND jsonb_typeof(delivery_evidence->'accepted')='array'
             AND delivery_evidence->'accepted' @> (delivery_evidence->'items')
             AND delivery_evidence->'items' @> (delivery_evidence->'accepted')
             AND delivered_items @> (delivery_evidence->'items')
             AND delivery_evidence->'items' @> delivered_items))) IS TRUE);
ALTER TABLE public.scheduled_task_deliveries ADD CONSTRAINT scheduled_task_deliveries_rollback_402
    CHECK ((status <> 'delivering'
           AND NOT (status='pending' AND target_context->>'type' IS DISTINCT FROM 'web' AND delivery_evidence IS NULL
                    AND (attempt_count > 0))
           AND (delivery_evidence IS NULL OR delivery_evidence='{}' OR
                (status='delivered' AND target_context->>'type' IS DISTINCT FROM 'web' AND
             delivery_evidence->>'state'='accepted'
             AND delivery_evidence->'target'=target_context
             AND nullif(btrim(delivery_evidence->>'source_version'),'') IS NOT NULL
             AND jsonb_typeof(delivery_evidence->'items')='array'
             AND delivery_evidence->'items'<>'[]'
             AND jsonb_typeof(delivery_evidence->'accepted')='array'
             AND delivery_evidence->'accepted' @> (delivery_evidence->'items')
             AND delivery_evidence->'items' @> (delivery_evidence->'accepted')))) IS TRUE);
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
CREATE OR REPLACE FUNCTION public.save_scheduled_web_delivery(p_delivery_id uuid, p_lease_token uuid) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE d scheduled_task_deliveries%ROWTYPE; c conversations%ROWTYPE; inserted UUID;
BEGIN
 SELECT * INTO d FROM scheduled_task_deliveries WHERE id=p_delivery_id FOR UPDATE;
 IF NOT FOUND OR d.status <> 'delivering' OR d.lease_token IS DISTINCT FROM p_lease_token
    OR d.lease_expires_at <= NOW() THEN
  RETURN jsonb_build_object('outcome','ownership_lost');
 END IF;
 IF d.target_context->>'type' <> 'web' THEN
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
 INSERT INTO messages(id,conversation_id,org_id,role,content,status)
 VALUES(d.id,c.id,d.org_id,'assistant',d.payload->'content','completed')
 ON CONFLICT(id) DO NOTHING RETURNING id INTO inserted;
 IF inserted IS NULL AND NOT EXISTS (SELECT 1 FROM messages WHERE id=d.id AND conversation_id=c.id AND org_id=d.org_id) THEN
  RAISE EXCEPTION 'SCHEDULED_WEB_MESSAGE_CONFLICT';
 END IF;
 IF inserted IS NOT NULL THEN
  UPDATE conversations SET last_message_preview=LEFT(d.payload->>'text',100),
   message_count=COALESCE(message_count,0)+1, updated_at=NOW() WHERE id=c.id;
 END IF;
 UPDATE scheduled_task_runs SET result_message_id=d.id WHERE id=d.run_id AND org_id=d.org_id;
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
        WHEN v_pending > 0 AND v_delivered = 0 THEN 'queued'
        WHEN v_pending > 0 THEN 'retrying'
        WHEN v_dead = 0 THEN 'pushed'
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
BEGIN
    IF p_lease_seconds NOT BETWEEN 15 AND 300 OR p_max_attempts < 1 THEN
        RAISE EXCEPTION 'DELIVERY_CLAIM_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;

    UPDATE conversation_deliveries
       SET status = 'dead', lease_token = NULL, lease_expires_at = NULL,
           last_error = COALESCE(
               last_error, 'delivery lease expired after max attempts'
           ),
           updated_at = NOW()
     WHERE status = 'delivering'
       AND lease_expires_at IS NOT NULL
       AND lease_expires_at <= NOW()
       AND attempt_count >= p_max_attempts;

    SELECT * INTO v_delivery
      FROM conversation_deliveries
     WHERE (
            status = 'pending'
            OR (
                status = 'delivering'
                AND lease_expires_at IS NOT NULL
                AND lease_expires_at <= NOW()
            )
       )
       AND next_attempt_at <= NOW()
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
           attempt_count = attempt_count + 1,
           lease_token = v_token,
           lease_expires_at = NOW() + make_interval(secs => p_lease_seconds),
           updated_at = NOW()
     WHERE id = v_delivery.id
     RETURNING * INTO v_delivery;

    RETURN jsonb_build_object(
        'outcome', 'claimed',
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
BEGIN
    IF p_lease_seconds NOT BETWEEN 15 AND 300 OR p_max_attempts < 1 THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_CLAIM_ARGUMENT_INVALID'
            USING ERRCODE = '22023';
    END IF;

    UPDATE scheduled_task_deliveries
       SET status = 'dead', lease_token = NULL, lease_expires_at = NULL,
           last_error = COALESCE(last_error, 'delivery lease expired after max attempts'),
           updated_at = NOW()
     WHERE status = 'delivering'
       AND lease_expires_at <= NOW()
       AND attempt_count >= p_max_attempts;

    SELECT * INTO v_delivery
      FROM scheduled_task_deliveries
     WHERE (
            status = 'pending'
            OR (status = 'delivering' AND lease_expires_at <= NOW())
       )
       AND next_attempt_at <= NOW()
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
           attempt_count = attempt_count + 1,
           lease_token = v_token,
           lease_expires_at = NOW() + make_interval(secs => p_lease_seconds),
           updated_at = NOW()
     WHERE id = v_delivery.id
     RETURNING * INTO v_delivery;

    RETURN jsonb_build_object(
        'outcome', 'claimed',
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
    IF p_lease_seconds NOT BETWEEN 15 AND 300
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
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;
    IF v_delivery.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('outcome', 'lease_expired');
    END IF;

    UPDATE conversation_deliveries
       SET lease_expires_at = NOW() + make_interval(secs => p_lease_seconds),
           delivered_items = COALESCE(p_delivered_items, delivered_items),
           updated_at = NOW()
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
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    UPDATE conversation_deliveries
       SET status = 'delivered',
           delivered_items = p_delivered_items,
           delivered_at = NOW(),
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = NULL,
           updated_at = NOW()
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
    IF p_max_attempts < 1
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
               ELSE NOW() + make_interval(secs => v_delay_seconds)
           END,
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = LEFT(p_error, 2000),
           updated_at = NOW()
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
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;

    UPDATE scheduled_task_deliveries
       SET status = 'delivered', delivered_at = NOW(),
           lease_token = NULL, lease_expires_at = NULL, last_error = NULL,
           updated_at = NOW()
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
    IF p_max_attempts < 1 OR COALESCE(p_error, '') = '' THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_FAIL_ARGUMENT_INVALID'
            USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_delivery FROM scheduled_task_deliveries
     WHERE id = p_delivery_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_DELIVERY_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    IF v_delivery.status <> 'delivering'
       OR v_delivery.lease_token IS DISTINCT FROM p_lease_token
       OR v_delivery.lease_expires_at <= NOW() THEN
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
               ELSE NOW() + make_interval(secs => v_delay_seconds)
           END,
           lease_token = NULL,
           lease_expires_at = NULL,
           last_error = LEFT(p_error, 2000),
           updated_at = NOW()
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
DROP FUNCTION public.delivery_item_evidence(text,uuid,uuid,jsonb,text,jsonb,text,text,uuid);
ALTER TABLE public.conversation_deliveries DROP CONSTRAINT conversation_deliveries_rollback_402, DROP COLUMN delivery_evidence;
ALTER TABLE public.scheduled_task_deliveries DROP CONSTRAINT scheduled_task_deliveries_rollback_402, DROP COLUMN delivery_evidence;
RESET ROLE;
