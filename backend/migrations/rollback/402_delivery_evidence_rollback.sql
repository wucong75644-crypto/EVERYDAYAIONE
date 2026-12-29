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
        ('public.claim_scheduled_task_delivery(integer, integer)'::regprocedure,'2556b8d97077109050eac649aaab223f'),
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
-- Keep the four public entry points and their worker-scope checks intact.
-- Only the reviewed INVOKER bodies may change, either all public or all private.
SET LOCAL search_path = pg_catalog, public;
DO $conversation$
DECLARE
    wrapper_path CONSTANT boolean := to_regprocedure('public._assert_wecom_delivery_worker_scope()') IS NOT NULL;
    before_row pg_proc%ROWTYPE;
    after_row pg_proc%ROWTYPE;
    entry pg_proc%ROWTYPE;
    helper pg_proc%ROWTYPE;
    target record;
    definition text;
    owner_acl CONSTANT text := '{everydayai=X/everydayai}';
BEGIN
    IF wrapper_path THEN
        SELECT * INTO STRICT helper FROM pg_proc WHERE oid='public._assert_wecom_delivery_worker_scope()'::regprocedure;
        IF helper.proowner <> 'everydayai'::regrole OR helper.proacl::text IS DISTINCT FROM owner_acl
           OR encode(sha256(convert_to(pg_get_functiondef(helper.oid),'UTF8')),'hex')
              <> 'c58817069440819f6b6cd5ba9947687b0c2e9881915dd98c3dbab3f602da2d02' THEN
            RAISE EXCEPTION 'DELIVERY_SCOPE_DEFINITION_DRIFT';
        END IF;
    END IF;
    FOR target IN SELECT * FROM (VALUES
        ('public.claim_conversation_delivery(integer,integer)',
         'public._claim_conversation_delivery_core(integer,integer)',
         'd082ed6b3078b9aeb50dedb64d9c041fb523d00298557874dac0f776ab73cb71',
         'a47b0325ebb84dc70c78d2c338552ab69cdec77b2b2eaca9a6a5142911aea36c',
         '9081c1deb742ac9fb460919572377b5640847cc9ecd044baa92288bc54847364',
         'd8ade1f4f228c167ea1f4c504888b1e71b1cf9db0c99f88edcaa4db70a5be79b',
         '3a7141df885fa5e2fd284fe225dfeeb8182b7858b6b4cd2898b381a32939b18e',
         $new_body$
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
$new_body$),
        ('public.renew_conversation_delivery(uuid,uuid,integer,jsonb)',
         'public._renew_conversation_delivery_core(uuid,uuid,integer,jsonb)',
         '9c6d26d86a16ba0bb55d9abcf809c042e7f24f853a58059a66aab916bc3b321e',
         '20dbe13d00a23b04f6665562340589f820177e898003d1888263b26e3dec5f16',
         '1e9794488b29459564b2771ea76076eed90c286e3530e5bb96a47aaea64fed6b',
         'd1a5096d467f1488f3e91b9f918e8410b6a33c4462a5c815effb1f1882904d1d',
         '9f40529a545ac6eba14dfdafe1816e7cab71d836cd44ab50e0d9b43ff0fddfdf',
         $new_body$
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
$new_body$),
        ('public.complete_conversation_delivery(uuid,uuid,jsonb)',
         'public._complete_conversation_delivery_core(uuid,uuid,jsonb)',
         'd364ad393fe4332e4fed75393016fe707cac2eed0fbd50fb8431a9950b84863e',
         '211e2963e782089e55606b9e50d71138c70971dddec97889a044a6ea5831014f',
         'fe173488d19d9e5d1914cc74d33fd4389a0a96cb96b87c3c7b8cb02a86ffe33a',
         'f5ceab404efc5f09ec3ac27deb2e4a36e70faa02eab09e766badb9d87f14d2c8',
         '44b18ecb34d7dbb92ea439618349bfc7f5f5b66c529aa4182738b6f38cf8947e',
         $new_body$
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
$new_body$),
        ('public.fail_conversation_delivery(uuid,uuid,text,jsonb,integer)',
         'public._fail_conversation_delivery_core(uuid,uuid,text,jsonb,integer)',
         '9f8926175ba2c19eb3d4023a135ede0b0c6fc7419ac2559cbbdb5c61f5de3cc4',
         '07d997749e352a81d0549c0aff8c1efc886a0473737374cb1579530b139d08d4',
         '76e7b0ee8085915d3e9838ab464a245fe7627288cb97198f972d91625069f85b',
         '78783bf03bfb303efa02c2640e6bcb26bf600503bd0d9c21cc0f0802a847164d',
         '196fa0934eba09584a0f981decc6445b0043ead2c7f3c9bb652f0e72f9481b68',
         $new_body$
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
$new_body$)
    ) AS reviewed(entry_sig, core_sig, wrapper_sha, direct_before, direct_after, core_before, core_after, new_body)
    LOOP
        IF wrapper_path IS DISTINCT FROM (to_regprocedure(target.core_sig) IS NOT NULL) THEN
            RAISE EXCEPTION 'DELIVERY_MIXED_WRAPPER_SET';
        END IF;
        SELECT * INTO STRICT entry FROM pg_proc WHERE oid=target.entry_sig::regprocedure;
        IF wrapper_path AND (
            entry.proowner <> 'everydayai'::regrole OR NOT entry.prosecdef
            OR entry.proacl::text IS DISTINCT FROM '{everydayai=X/everydayai,everydayai_worker=X/everydayai}'
            OR encode(sha256(convert_to(pg_get_functiondef(entry.oid),'UTF8')),'hex') <> target.wrapper_sha
        ) THEN
            RAISE EXCEPTION 'DELIVERY_WRAPPER_DRIFT: %', target.entry_sig;
        END IF;
        SELECT * INTO STRICT before_row FROM pg_proc
         WHERE oid=(CASE WHEN wrapper_path THEN target.core_sig ELSE target.entry_sig END)::regprocedure;
        definition := pg_get_functiondef(before_row.oid);
        IF before_row.proowner <> 'everydayai'::regrole OR before_row.prosecdef
           OR (wrapper_path AND before_row.proacl::text IS DISTINCT FROM owner_acl)
           OR encode(sha256(convert_to(definition,'UTF8')),'hex') IS DISTINCT FROM
              (CASE WHEN wrapper_path THEN target.core_before ELSE target.direct_before END)
           OR cardinality(string_to_array(definition,before_row.prosrc)) <> 2 THEN
            RAISE EXCEPTION 'DELIVERY_EVIDENCE_UNREVIEWED_FUNCTION: %', before_row.oid::regprocedure;
        END IF;
        EXECUTE replace(definition,before_row.prosrc,target.new_body);
        SELECT * INTO STRICT after_row FROM pg_proc WHERE oid=before_row.oid;
        IF encode(sha256(convert_to(pg_get_functiondef(after_row.oid),'UTF8')),'hex') IS DISTINCT FROM
           (CASE WHEN wrapper_path THEN target.core_after ELSE target.direct_after END)
           OR to_jsonb(after_row) - 'prosrc' - 'proargdefaults' IS DISTINCT FROM
              to_jsonb(before_row) - 'prosrc' - 'proargdefaults'
           OR (wrapper_path AND NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid=entry.oid AND to_jsonb(p)=to_jsonb(entry))) THEN
            RAISE EXCEPTION 'DELIVERY_EVIDENCE_REWRITE_FAILED: %', target.entry_sig;
        END IF;
    END LOOP;
    IF wrapper_path AND NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid=helper.oid AND to_jsonb(p)=to_jsonb(helper)) THEN
        RAISE EXCEPTION 'DELIVERY_SCOPE_CHANGED';
    END IF;
END $conversation$;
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
        ('public.claim_scheduled_task_delivery(integer, integer)'::regprocedure,'ea03b5b0dc4ea93f8c87bda84c2a158c'),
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
