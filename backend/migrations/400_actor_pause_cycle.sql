-- Drain control writers first. Only the reviewed 239 and live snapshot
-- bodies are supported. Preserve 346 lock ordering, owner and all grants.
RESET ROLE;
DO $cycle$
DECLARE
    installed record;
    message_type oid;
    definition text;
    expected_append_hash text;
BEGIN

    SELECT oid, pg_get_userbyid(proowner) AS owner_name, prosrc, prosecdef INTO STRICT installed
      FROM pg_proc WHERE oid = 'public.append_conversation_control_command(uuid,uuid,uuid,text,text,jsonb)'::regprocedure;
    expected_append_hash := CASE md5(installed.prosrc)
        WHEN '113b15c8b03dee2d245da22b18df4bdf' THEN '4ef57f43fb70a0a5419d9d1cbb39295c'
        WHEN 'aabef64cdeb49e790084b3228176413f' THEN '56e17a2c6cb64cc1a0eb62865496796f'
    END;
    IF installed.owner_name NOT IN ('everydayai', 'everydayai_owner')
       OR installed.prosecdef OR expected_append_hash IS NULL THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_UNSUPPORTED: append_conversation_control_command';
    END IF;
    definition := pg_get_functiondef(installed.oid);
    definition := replace(definition, $old$    INSERT INTO conversation_control_events($old$, $new$    -- One pending pause survives worker takeover. After resume, claim
    -- advances execution_attempt and a new pause gets its own event.
    IF p_event_type = 'pause' AND BTRIM(p_dedupe_key) = 'pause:' || p_task_id::TEXT THEN
        IF p_payload ? 'execution_attempt'
           AND (p_payload->'execution_attempt') IS DISTINCT FROM to_jsonb(v_task.execution_attempt) THEN
            RETURN jsonb_build_object('outcome', 'stale_attempt',
                                      'execution_attempt', v_task.execution_attempt);
        END IF;
        SELECT * INTO v_event FROM conversation_control_events
         WHERE task_id = p_task_id AND status = 'pending'
           AND event_type = 'pause'
           AND (dedupe_key = 'pause:' || p_task_id::TEXT
                OR dedupe_key ~ ('^pause:' || p_task_id::TEXT || ':attempt:[0-9]+$'))
         ORDER BY event_sequence LIMIT 1;
        IF FOUND THEN
            RETURN jsonb_build_object('outcome', 'enqueued', 'event_id', v_event.id,
                'event_sequence', v_event.event_sequence, 'already_enqueued', TRUE,
                'payload', v_event.payload);
        END IF;
        p_dedupe_key := BTRIM(p_dedupe_key) || ':attempt:' || v_task.execution_attempt::TEXT;
    END IF;
    INSERT INTO conversation_control_events($new$);
    definition := replace(definition, $old$    RETURN jsonb_build_object(
        'outcome', 'enqueued'$old$, $new$    IF p_event_type = 'pause'
       AND (v_event.status IS DISTINCT FROM 'pending' OR v_event.event_type IS DISTINCT FROM 'pause') THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_EVENT_NOT_PENDING' USING ERRCODE = '55000';
    END IF;
    RETURN jsonb_build_object(
        'outcome', 'enqueued'$new$);
    EXECUTE format('SET LOCAL ROLE %I', installed.owner_name);
    EXECUTE definition;
    RESET ROLE;
    IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = installed.oid) IS DISTINCT FROM expected_append_hash THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_REWRITE_FAILED';
    END IF;

    SELECT oid, pg_get_userbyid(proowner) AS owner_name, prosrc, prosecdef INTO STRICT installed
      FROM pg_proc WHERE oid = 'public.agent_task_legacy_pause_generation_turn_owned(uuid,uuid,text)'::regprocedure;
    IF installed.owner_name NOT IN ('everydayai', 'everydayai_owner')
       OR installed.prosecdef OR md5(installed.prosrc) NOT IN ('4b315fa32edae89ca625d343cd51b20e', 'c21ad0c393cf26acaa85375f757cfd19') THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_UNSUPPORTED: agent_task_legacy_pause_generation_turn_owned';
    END IF;
    definition := pg_get_functiondef(installed.oid);
    definition := replace(definition, $old$dedupe_key = 'pause:' || p_task_id::TEXT$old$, $new$event_type = 'pause'
       AND (dedupe_key = 'pause:' || p_task_id::TEXT
            OR dedupe_key ~ ('^pause:' || p_task_id::TEXT || ':attempt:[0-9]+$'))$new$);
    EXECUTE format('SET LOCAL ROLE %I', installed.owner_name);
    EXECUTE definition;
    RESET ROLE;
    IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = installed.oid) NOT IN ('3684219de1fe4d615654bed935b55030', '058c3e77553493b15235df475862f1a6') THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_REWRITE_FAILED';
    END IF;

    -- 240 used TEXT for message storage. Preserve TEXT installations;
    -- JSONB installations must assign native blocks, including on pause.
    SELECT atttypid INTO STRICT message_type FROM pg_attribute
     WHERE attrelid = 'public.messages'::regclass AND attname = 'content' AND NOT attisdropped;
    IF message_type NOT IN ('text'::regtype, 'jsonb'::regtype) THEN
        RAISE EXCEPTION 'ACTOR_MESSAGE_CONTENT_UNSUPPORTED';
    END IF;

    SELECT oid, pg_get_userbyid(proowner) AS owner_name, prosrc, prosecdef INTO STRICT installed
      FROM pg_proc WHERE oid = 'public.materialize_actor_cancel_snapshot(uuid)'::regprocedure;
    IF installed.owner_name NOT IN ('everydayai', 'everydayai_owner') OR installed.prosecdef
       OR md5(installed.prosrc) <> (CASE WHEN message_type = 'text'::regtype
          THEN '104e047225f3af9b6f81000b40d58c95' ELSE '104e047225f3af9b6f81000b40d58c95' END) THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_UNSUPPORTED: materialize_actor_cancel_snapshot';
    END IF;
    IF message_type = 'jsonb'::regtype THEN
        definition := pg_get_functiondef(installed.oid);
        definition := replace(definition, 'UPDATE messages SET content = v_content::TEXT', 'UPDATE messages SET content = v_content');
        definition := replace(definition, 'public.actor_message_text_to_blocks(v_message.content)', 'public.actor_message_text_to_blocks(v_message.content::TEXT)');
        EXECUTE format('SET LOCAL ROLE %I', installed.owner_name);
        EXECUTE definition;
        RESET ROLE;
        IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = installed.oid) <> 'f0c08123e2b7b1c5cc208bed25e5ddf6' THEN
            RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_REWRITE_FAILED';
        END IF;
    END IF;

    SELECT oid, pg_get_userbyid(proowner) AS owner_name, prosrc, prosecdef INTO STRICT installed
      FROM pg_proc WHERE oid = 'public.materialize_actor_pause_snapshot(uuid)'::regprocedure;
    IF installed.owner_name NOT IN ('everydayai', 'everydayai_owner') OR installed.prosecdef
       OR md5(installed.prosrc) <> (CASE WHEN message_type = 'text'::regtype
          THEN '1f230a3c62a067b31c14eac7b1de4f2a' ELSE '1f230a3c62a067b31c14eac7b1de4f2a' END) THEN
        RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_UNSUPPORTED: materialize_actor_pause_snapshot';
    END IF;
    IF message_type = 'jsonb'::regtype THEN
        definition := pg_get_functiondef(installed.oid);
        definition := replace(definition, 'UPDATE messages SET content = v_content::TEXT', 'UPDATE messages SET content = v_content');
        EXECUTE format('SET LOCAL ROLE %I', installed.owner_name);
        EXECUTE definition;
        RESET ROLE;
        IF (SELECT md5(prosrc) FROM pg_proc WHERE oid = installed.oid) <> '0c4871ff6ab6a27322eeb0e9889dfe62' THEN
            RAISE EXCEPTION 'ACTOR_PAUSE_CYCLE_REWRITE_FAILED';
        END IF;
    END IF;
END $cycle$;
