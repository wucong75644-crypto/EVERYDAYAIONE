-- 410: Use the locked ChangeSet for the deadline and the first scheduled
-- effect. Preserve the existing RPC signatures, grants and invoker policies.

-- Keep both RPCs in one transaction. Never transfer ownership or extend grants.
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '2s';
DO $commit_gate$
DECLARE
    saved_role CONSTANT text := current_setting('role');
    signatures CONSTANT text[] := ARRAY[
        'public.transition_change_set(uuid,uuid,text,text,text,text,text,jsonb)',
        'public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)'
    ];
    source_hashes CONSTANT text[] := ARRAY[
        '764d0894cbd8090120206b8b4630cc32e13d7bcabce7683443b190db3152262a',
        '3601f3707b2b6d1c2e582ec1007cdaae3a4c356e4dec248a944d74593427a9cf'
    ];
    target_hashes CONSTANT text[] := ARRAY[
        'd00757a6089fdf0254cab307988c0b5f8d9372ff3b0fc77588abd1fcdda39776',
        'ece833e985a81a0ee942559b1a29c445c2e66b84d935c05bab9344fae0d27a49'
    ];
    installed pg_proc%ROWTYPE;
    original_ids oid[];
    owners oid[];
    grants text[];
    hashes text[];
BEGIN
    FOR i IN 1..2 LOOP
        SELECT * INTO STRICT installed FROM pg_proc WHERE oid = signatures[i]::regprocedure;
        IF installed.proowner NOT IN ('everydayai'::regrole, 'everydayai_owner'::regrole)
           OR NOT has_schema_privilege(installed.proowner, 'public', 'CREATE')
           OR installed.prosecdef OR installed.proacl IS NULL
           OR NOT has_function_privilege('everydayai', installed.oid, 'EXECUTE')
           OR EXISTS (
               SELECT FROM aclexplode(installed.proacl)
               WHERE grantee NOT IN (installed.proowner, 'everydayai'::regrole)
                  OR grantor <> installed.proowner OR is_grantable
           ) THEN
            RAISE EXCEPTION 'CHANGE_SET_RPC_PERMISSION_DRIFT %', signatures[i];
        END IF;
        original_ids[i] := installed.oid;
        owners[i] := installed.proowner;
        grants[i] := installed.proacl::text;
        hashes[i] := encode(sha256(convert_to(pg_get_functiondef(installed.oid), 'UTF8')), 'hex');
    END LOOP;
    IF hashes = target_hashes THEN
        RETURN;
    ELSIF hashes IS DISTINCT FROM source_hashes THEN
        RAISE EXCEPTION 'CHANGE_SET_RPC_DEFINITION_DRIFT';
    END IF;

    PERFORM set_config('role', pg_get_userbyid(owners[1]), true);
CREATE OR REPLACE FUNCTION public.transition_change_set(
    p_change_set_id UUID,
    p_org_id UUID,
    p_expected_status TEXT,
    p_next_status TEXT,
    p_actor_id TEXT,
    p_actor_type TEXT,
    p_event_type TEXT,
    p_payload JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public
AS $$
DECLARE
    v_row public.change_sets%ROWTYPE;
    v_from_status TEXT;
    v_sequence BIGINT;
    v_decided_at TIMESTAMPTZ;
BEGIN
    SELECT * INTO v_row
      FROM public.change_sets
     WHERE id = p_change_set_id AND org_id = p_org_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('outcome', 'missing');
    END IF;

    IF v_row.status <> p_expected_status THEN
        RETURN jsonb_build_object('outcome', 'state_conflict', 'change_set', to_jsonb(v_row));
    END IF;

    -- 到期优先于后续人工操作；committing 由恢复器处理，避免业务提交中途被过期抢占。
    -- NOW() is fixed at transaction start. A concurrent updater can hold the
    -- row lock until after this request's deadline.
    v_decided_at := clock_timestamp();
    IF v_row.expires_at <= v_decided_at
       AND v_row.status NOT IN ('applied', 'cancelled', 'rejected', 'failed', 'expired', 'conflicted', 'committing')
       AND p_next_status <> 'expired' THEN
        v_from_status := v_row.status;
        UPDATE public.change_sets
           SET status = 'expired', updated_by = p_actor_id, updated_by_type = p_actor_type,
               revision = revision + 1, updated_at = v_decided_at,
               audit_subject = audit_subject || jsonb_build_object('last_actor_id', p_actor_id, 'last_actor_type', p_actor_type)
         WHERE id = v_row.id
         RETURNING * INTO v_row;
        SELECT COALESCE(MAX(sequence), 0) + 1 INTO v_sequence
          FROM public.change_events WHERE change_set_id = v_row.id;
        INSERT INTO public.change_events(
            change_set_id, org_id, sequence, event_type, from_status, to_status,
            actor_id, actor_type, payload
        ) VALUES (
            v_row.id, v_row.org_id, v_sequence, 'expired', v_from_status, 'expired',
            p_actor_id, p_actor_type, '{}'::JSONB
        );
        -- Older clients accept a returned 'expired' row as a normal transition.
        -- Use their conflict branch on a refused commit, preserving the expired
        -- row and event without throwing and rolling back the transition.
        RETURN jsonb_build_object(
            'outcome', CASE WHEN p_next_status = 'committing' THEN 'state_conflict' ELSE 'expired' END,
            'change_set', to_jsonb(v_row)
        );
    END IF;

    IF NOT (
        (v_row.status = 'draft' AND p_next_status IN ('resolving', 'cancelled', 'expired')) OR
        (v_row.status = 'resolving' AND p_next_status IN ('proposed', 'failed', 'cancelled', 'expired')) OR
        (v_row.status = 'proposed' AND p_next_status IN ('validating', 'rejected', 'failed', 'cancelled', 'expired')) OR
        (v_row.status = 'validating' AND p_next_status IN ('preflighting', 'rejected', 'failed', 'cancelled', 'expired', 'conflicted')) OR
        (v_row.status = 'preflighting' AND p_next_status IN ('awaiting_approval', 'committing', 'rejected', 'failed', 'cancelled', 'expired', 'conflicted')) OR
        (v_row.status = 'awaiting_approval' AND p_next_status IN ('committing', 'rejected', 'failed', 'cancelled', 'expired', 'conflicted')) OR
        (v_row.status = 'committing' AND p_next_status IN ('applied', 'failed', 'conflicted'))
    ) THEN
        RETURN jsonb_build_object('outcome', 'invalid_transition', 'change_set', to_jsonb(v_row));
    END IF;

    -- Only checked, explicit task requests can skip an additional approval.
    IF v_row.status = 'preflighting' AND p_next_status = 'committing' AND NOT COALESCE((
        v_row.resource_type = 'scheduled_task'
        AND v_row.operation IN ('create','update','pause','resume')
        AND v_row.created_by = p_actor_id AND p_actor_type = 'user'
        AND p_event_type = 'request_accepted'
        AND v_row.policy_snapshot->'requires_approval' = 'false'::JSONB
        AND v_row.policy_snapshot->>'risk_level' IN ('low','medium')
        AND v_row.policy_snapshot#>>'{submission,version}' = 'scheduled_task.submit.v1'
        AND v_row.policy_snapshot#>>'{submission,mode}' = 'apply_if_allowed'
        AND v_row.policy_snapshot#>>'{submission,actor_id}' = p_actor_id
        AND NOT EXISTS (
            SELECT 1 FROM (VALUES ('authorization'),('validation'),('preflight')) AS required(kind)
             WHERE NOT EXISTS (
                SELECT 1 FROM public.change_checks c
                 WHERE c.change_set_id=v_row.id AND c.org_id=v_row.org_id
                   AND c.check_type=required.kind
                   AND (c.status='passed' OR (required.kind='preflight' AND c.status='skipped'))
                   AND COALESCE(c.result->'passed', 'true'::JSONB) = 'true'::JSONB
             )
        )
    ), FALSE) THEN
        RETURN jsonb_build_object('outcome','invalid_transition','change_set',to_jsonb(v_row));
    END IF;

    v_from_status := v_row.status;
    UPDATE public.change_sets
       SET status = p_next_status,
           updated_by = p_actor_id,
           updated_by_type = p_actor_type,
           committed_revision = CASE WHEN p_next_status = 'applied' THEN p_payload->>'new_revision' ELSE committed_revision END,
           error_code = CASE WHEN p_next_status = 'failed' THEN COALESCE(p_payload->>'error_type', 'changeset_failed') ELSE error_code END,
           error_message = CASE WHEN p_next_status = 'failed' THEN p_payload->>'error_message' ELSE error_message END,
           conflict = CASE WHEN p_next_status = 'conflicted' THEN p_payload ELSE conflict END,
           audit_subject = audit_subject || jsonb_build_object('last_actor_id', p_actor_id, 'last_actor_type', p_actor_type),
           revision = revision + 1,
           updated_at = v_decided_at
     WHERE id = v_row.id
     RETURNING * INTO v_row;
    SELECT COALESCE(MAX(sequence), 0) + 1 INTO v_sequence
      FROM public.change_events WHERE change_set_id = v_row.id;
    INSERT INTO public.change_events(
        change_set_id, org_id, sequence, event_type, from_status, to_status,
        actor_id, actor_type, payload
    ) VALUES (
        v_row.id, v_row.org_id, v_sequence, p_event_type, v_from_status, p_next_status,
        p_actor_id, p_actor_type, COALESCE(p_payload, '{}'::JSONB)
    );
    RETURN jsonb_build_object('outcome', 'transitioned', 'change_set', to_jsonb(v_row));
END;
$$;

    PERFORM set_config('role', saved_role, true);
    PERFORM set_config('role', pg_get_userbyid(owners[2]), true);
CREATE OR REPLACE FUNCTION public.commit_scheduled_task_changeset(
    p_change_set_id UUID,
    p_org_id UUID,
    p_user_id UUID,
    p_task_id UUID,
    p_operation TEXT,
    p_base_revision BIGINT,
    p_definition JSONB,
    p_idempotency_key TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public
AS $$
DECLARE
    v_change public.change_sets%ROWTYPE;
    v_task public.scheduled_tasks%ROWTYPE;
    v_receipt public.scheduled_task_change_receipts%ROWTYPE;
    v_new_revision BIGINT;
    v_result JSONB;
    v_next_run_at TIMESTAMPTZ;
    v_weekdays SMALLINT[];
BEGIN
    IF p_operation NOT IN ('create','update','pause','resume','delete')
       OR p_definition IS NULL OR jsonb_typeof(p_definition) <> 'object'
       OR COALESCE(p_idempotency_key, '') = '' THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_CHANGE_ARGUMENT_INVALID'
            USING ERRCODE = '22023';
    END IF;

    -- Acquire the change row before the receipt and task. Serializes retries
    -- even before the first receipt exists. An authorized administrator may
    -- differ from the proposer, so bind the actor to the commit transition.
    SELECT * INTO v_change
      FROM public.change_sets
     WHERE id = p_change_set_id AND org_id = p_org_id
     FOR UPDATE;
    IF NOT FOUND OR p_user_id IS NULL
       OR v_change.resource_type <> 'scheduled_task'
       OR v_change.resource_id IS DISTINCT FROM p_task_id::text
       OR v_change.operation IS DISTINCT FROM p_operation
       OR v_change.base_revision IS DISTINCT FROM p_base_revision::text
       OR v_change.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR v_change.proposed_snapshot IS DISTINCT FROM p_definition
       OR NOT EXISTS (
           SELECT 1 FROM public.change_events e
            WHERE e.change_set_id = p_change_set_id AND e.org_id = p_org_id
              AND e.to_status = 'committing'
              AND e.from_status IN ('awaiting_approval', 'preflighting')
              AND e.actor_type = 'user' AND e.actor_id = p_user_id::text
       ) THEN
        RETURN jsonb_build_object('outcome','conflict','reason','change_set_binding_mismatch');
    END IF;

    SELECT * INTO v_receipt
      FROM public.scheduled_task_change_receipts
     WHERE org_id = p_org_id AND idempotency_key = p_idempotency_key
     FOR UPDATE;
    IF FOUND THEN
        IF v_receipt.change_set_id IS DISTINCT FROM p_change_set_id
           OR v_receipt.task_id IS DISTINCT FROM p_task_id
           OR v_receipt.operation IS DISTINCT FROM p_operation
           OR v_receipt.base_revision IS DISTINCT FROM p_base_revision THEN
            RETURN jsonb_build_object('outcome','conflict','reason','receipt_binding_mismatch');
        END IF;
        RETURN jsonb_build_object(
            'outcome', 'duplicate', 'task_id', v_receipt.task_id,
            'new_revision', v_receipt.new_revision, 'result', v_receipt.result
        );
    END IF;

    -- A previously authorized commit can finish after its approval deadline.
    -- A missing receipt for any other state must never cause a new effect.
    IF v_change.status <> 'committing' THEN
        RETURN jsonb_build_object('outcome','conflict','reason','change_set_not_committing');
    END IF;

    IF p_operation = 'create' THEN
        IF p_base_revision <> 0 THEN
            RETURN jsonb_build_object('outcome', 'conflict', 'reason', 'create_base_revision_must_be_zero');
        END IF;
        INSERT INTO public.scheduled_tasks(
            id, org_id, user_id, name, prompt, cron_expr, schedule_type,
            weekdays, day_of_month, run_at, timezone, push_target, template_file,
            status, max_credits, retry_count, timeout_sec, next_run_at,
            run_count, consecutive_failures, execution_policy, plan_snapshot, data_scope, revision, skill_revision_snapshot, origin_conversation_id, notification_policy, interval_minutes
        ) VALUES (
            p_task_id, p_org_id, p_user_id, p_definition->>'name', p_definition->>'prompt',
            NULLIF(p_definition->>'cron_expr',''), p_definition->>'schedule_type',
            CASE WHEN jsonb_typeof(p_definition->'weekdays') = 'array'
                 THEN ARRAY(SELECT jsonb_array_elements_text(p_definition->'weekdays')::smallint)
                 ELSE NULL END,
            NULLIF(p_definition->>'day_of_month','')::smallint,
            NULLIF(p_definition->>'run_at','')::timestamptz,
            COALESCE(p_definition->>'timezone', 'Asia/Shanghai'),
            p_definition->'push_target', p_definition->'template_file', 'active',
            COALESCE((p_definition->>'max_credits')::integer, 10),
            COALESCE((p_definition->>'retry_count')::smallint, 1),
            COALESCE((p_definition->>'timeout_sec')::integer, 180),
            NULLIF(p_definition->>'next_run_at','')::timestamptz,
            0, 0, p_definition->'execution_policy', p_definition->'plan_snapshot',
            COALESCE(p_definition->'data_scope', '{"kind":"task_prompt"}'::JSONB), 1,
            COALESCE(p_definition->'skill_revision_snapshot','{"version":1,"skills":[]}'::jsonb),
            NULLIF(p_definition->>'origin_conversation_id','')::uuid,
            COALESCE(p_definition->'notification_policy','{"mode":"always"}'::jsonb),
            NULLIF(p_definition->>'interval_minutes','')::integer
        ) RETURNING * INTO v_task;
        v_new_revision := v_task.revision;
        v_result := jsonb_build_object('outcome','created','task_id',v_task.id,'new_revision',v_new_revision);
    ELSE
        SELECT * INTO v_task
          FROM public.scheduled_tasks
         WHERE id = p_task_id AND org_id = p_org_id
         FOR UPDATE;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('outcome', 'conflict', 'reason', 'task_not_found');
        END IF;
        IF v_task.revision <> p_base_revision THEN
            RETURN jsonb_build_object(
                'outcome', 'conflict', 'reason', 'base_revision_mismatch',
                'current_revision', v_task.revision, 'base_revision', p_base_revision
            );
        END IF;
        IF v_task.status = 'running' AND p_operation NOT IN ('pause','resume') THEN
            RETURN jsonb_build_object('outcome', 'conflict', 'reason', 'task_running');
        END IF;

        IF p_operation = 'delete' THEN
            v_new_revision := v_task.revision + 1;
            DELETE FROM public.scheduled_tasks WHERE id = v_task.id;
            v_result := jsonb_build_object('outcome','deleted','task_id',v_task.id,'new_revision',v_new_revision);
        ELSE
            IF p_operation = 'pause' THEN
                UPDATE public.scheduled_tasks
                   SET schedule_enabled = FALSE, run_previous_status = 'paused',
                       status = CASE WHEN status='running' THEN 'running' ELSE 'paused' END,
                       next_run_at = NULL, revision = revision + 1,
                       updated_at = NOW()
                 WHERE id = v_task.id
                 RETURNING * INTO v_task;
                v_result := jsonb_build_object('outcome','paused','task_id',v_task.id,'new_revision',v_task.revision);
            ELSIF p_operation = 'resume' THEN
                v_next_run_at := NULLIF(p_definition->>'next_run_at','')::timestamptz;
                IF v_next_run_at IS NULL THEN
                    RAISE EXCEPTION 'SCHEDULED_TASK_RESUME_TIME_REQUIRED' USING ERRCODE = '22023';
                END IF;
                UPDATE public.scheduled_tasks
                   SET schedule_enabled = TRUE,
                       status = CASE WHEN status='running' THEN 'running' ELSE 'active' END,
                       next_run_at = CASE WHEN status='running' THEN NULL ELSE v_next_run_at END,
                       consecutive_failures = 0, revision = revision + 1,
                       updated_at = NOW()
                 WHERE id = v_task.id
                 RETURNING * INTO v_task;
                v_result := jsonb_build_object('outcome','resumed','task_id',v_task.id,'new_revision',v_task.revision);
            ELSE
                UPDATE public.scheduled_tasks
                   SET origin_conversation_id = NULLIF(p_definition->>'origin_conversation_id','')::uuid,
                       notification_policy = COALESCE(p_definition->'notification_policy','{"mode":"always"}'::jsonb),
                       interval_minutes = NULLIF(p_definition->>'interval_minutes','')::integer,
                       name = p_definition->>'name',
                       prompt = p_definition->>'prompt',
                       cron_expr = NULLIF(p_definition->>'cron_expr',''),
                       schedule_type = p_definition->>'schedule_type',
                       weekdays = CASE WHEN jsonb_typeof(p_definition->'weekdays') = 'array'
                                      THEN ARRAY(SELECT jsonb_array_elements_text(p_definition->'weekdays')::smallint)
                                      ELSE NULL END,
                       day_of_month = NULLIF(p_definition->>'day_of_month','')::smallint,
                       run_at = NULLIF(p_definition->>'run_at','')::timestamptz,
                       timezone = COALESCE(p_definition->>'timezone','Asia/Shanghai'),
                       push_target = p_definition->'push_target',
                       template_file = p_definition->'template_file',
                       max_credits = COALESCE((p_definition->>'max_credits')::integer, 10),
                       retry_count = COALESCE((p_definition->>'retry_count')::smallint, 1),
                       timeout_sec = COALESCE((p_definition->>'timeout_sec')::integer, 180),
                       next_run_at = NULLIF(p_definition->>'next_run_at','')::timestamptz,
                       skill_revision_snapshot = COALESCE(p_definition->'skill_revision_snapshot','{"version":1,"skills":[]}'::jsonb),
                       execution_policy = p_definition->'execution_policy',
                       plan_snapshot = p_definition->'plan_snapshot',
                       data_scope = COALESCE(p_definition->'data_scope', '{"kind":"task_prompt"}'::JSONB),
                       consecutive_failures = 0, revision = revision + 1,
                       updated_at = NOW()
                 WHERE id = v_task.id
                 RETURNING * INTO v_task;
                v_result := jsonb_build_object('outcome','updated','task_id',v_task.id,'new_revision',v_task.revision);
            END IF;
            v_new_revision := v_task.revision;
        END IF;
    END IF;

    INSERT INTO public.scheduled_task_change_receipts(
        org_id, change_set_id, idempotency_key, task_id, operation,
        base_revision, new_revision, result
    ) VALUES (
        p_org_id, p_change_set_id, p_idempotency_key, p_task_id, p_operation,
        p_base_revision, v_new_revision, v_result
    );
    RETURN v_result || jsonb_build_object('task', CASE WHEN p_operation = 'delete' THEN NULL ELSE to_jsonb(v_task) END);
END;
$$;

    PERFORM set_config('role', saved_role, true);
    FOR i IN 1..2 LOOP
        SELECT * INTO STRICT installed FROM pg_proc WHERE oid = signatures[i]::regprocedure;
        IF installed.oid <> original_ids[i] OR installed.proowner <> owners[i]
           OR installed.proacl::text IS DISTINCT FROM grants[i] OR installed.prosecdef
           OR encode(sha256(convert_to(pg_get_functiondef(installed.oid), 'UTF8')), 'hex')
                IS DISTINCT FROM target_hashes[i] THEN
            RAISE EXCEPTION 'CHANGE_SET_RPC_REPLACEMENT_FAILED %', signatures[i];
        END IF;
    END LOOP;
END;
$commit_gate$;
