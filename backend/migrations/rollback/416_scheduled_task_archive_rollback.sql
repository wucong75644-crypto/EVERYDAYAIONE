-- Transactional upgrade of the existing task and receipt contract.
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '2s';
DO $owner$
DECLARE owner_name text;
BEGIN
    SELECT pg_get_userbyid(relowner) INTO STRICT owner_name FROM pg_class
      WHERE oid='public.scheduled_tasks'::regclass;
    IF owner_name NOT IN ('everydayai','everydayai_owner') THEN
        RAISE EXCEPTION 'SCHEDULED_ARCHIVE_OWNER_DRIFT';
    END IF;
    PERFORM set_config('role', owner_name, true);
END $owner$;
LOCK TABLE public.scheduled_tasks, public.scheduled_task_deliveries IN ACCESS EXCLUSIVE MODE;
DO $retention$
BEGIN
    -- Validate all rows, including history hidden from the migration session by FORCE RLS.
    IF EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.scheduled_tasks'::regclass
               AND attname='archived_at' AND NOT attisdropped) THEN
        ALTER TABLE public.scheduled_tasks ADD CONSTRAINT archive_downgrade_empty CHECK (archived_at IS NULL);
        ALTER TABLE public.scheduled_tasks DROP CONSTRAINT archive_downgrade_empty;
    END IF;
    ALTER TABLE public.scheduled_task_change_receipts ADD CONSTRAINT archive_receipts_empty
        CHECK (result->>'retention' IS DISTINCT FROM 'archived');
    ALTER TABLE public.scheduled_task_change_receipts DROP CONSTRAINT archive_receipts_empty;
EXCEPTION WHEN check_violation THEN
    RAISE EXCEPTION 'SCHEDULED_ARCHIVE_COMPATIBLE_RUNTIME_REQUIRED';
END $retention$;
DROP TRIGGER IF EXISTS scheduled_delivery_archive_guard ON public.scheduled_task_deliveries;
DROP TRIGGER IF EXISTS scheduled_task_archive_guard ON public.scheduled_tasks;
DROP FUNCTION IF EXISTS public.guard_scheduled_archive();
ALTER TABLE public.scheduled_tasks DROP CONSTRAINT IF EXISTS scheduled_task_archive_state,
    DROP COLUMN IF EXISTS archived_at, DROP COLUMN IF EXISTS archived_change_id;
RESET ROLE;
DO $archive$
DECLARE
    original_role CONSTANT text := current_setting('role');
    signature CONSTANT regprocedure := 'public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)'::regprocedure;
    source_hash CONSTANT text := '2072aa3ddbc85be7182c0d9957457ffe4b45a536d58a7fac6b6036ec1b71a78b';
    target_hash CONSTANT text := '81661eb7aa97352318517e60f0ccc59bc335bb9272f3f04c10b7c6dd731d01a5';
    prior pg_proc%ROWTYPE;
    definition text;
    actual text;
BEGIN
    SELECT * INTO STRICT prior FROM pg_proc WHERE oid = signature;
    IF prior.proowner NOT IN ('everydayai'::regrole, 'everydayai_owner'::regrole)
       OR NOT has_schema_privilege(prior.proowner, 'public', 'CREATE')
       OR prior.prosecdef OR prior.proacl IS NULL
       OR NOT has_function_privilege('everydayai', signature, 'EXECUTE')
       OR EXISTS (SELECT FROM aclexplode(prior.proacl)
                  WHERE grantee NOT IN (prior.proowner, 'everydayai'::regrole)
                     OR grantor <> prior.proowner OR is_grantable) THEN
        RAISE EXCEPTION 'SCHEDULED_ARCHIVE_PERMISSION_DRIFT';
    END IF;
    definition := pg_get_functiondef(signature);
    actual := encode(sha256(convert_to(definition, 'UTF8')), 'hex');
    IF actual = target_hash THEN RETURN; END IF;
    IF actual IS DISTINCT FROM source_hash THEN
        RAISE EXCEPTION 'SCHEDULED_ARCHIVE_DEFINITION_DRIFT';
    END IF;
    definition := replace(definition, $old$        IF v_task.archived_at IS NOT NULL THEN
            RETURN jsonb_build_object('outcome','conflict','reason','task_archived');
        END IF;
        IF v_task.revision <> p_base_revision THEN$old$, $new$        IF v_task.revision <> p_base_revision THEN$new$);
    definition := replace(definition, $old$            IF v_change.diff->'archive_contract_version' IS DISTINCT FROM '1'::jsonb THEN
                RETURN jsonb_build_object('outcome','conflict','reason','delete_contract_outdated');
            END IF;
            IF NOT EXISTS (SELECT FROM public.change_events WHERE change_set_id=p_change_set_id
                AND org_id=p_org_id AND actor_id=p_user_id::text AND actor_type='user'
                AND event_type='confirmed' AND from_status='awaiting_approval' AND to_status='committing') THEN
                RETURN jsonb_build_object('outcome','conflict','reason','delete_confirmation_required');
            END IF;
            -- Do not wait on delivery rows. Web delivery can hold its own row first.
            IF EXISTS (SELECT FROM public.scheduled_task_deliveries d WHERE d.task_id=v_task.id
                       AND (d.status IN ('pending','delivering')
                            OR to_jsonb(d)#>>'{delivery_evidence,state}'='reserved')) THEN
                RETURN jsonb_build_object('outcome','conflict','reason','task_delivery_pending');
            END IF;
            UPDATE public.scheduled_tasks
               SET archived_at=clock_timestamp(), archived_change_id=p_change_set_id,
                   status='paused', schedule_enabled=false, next_run_at=NULL,
                   retry_config_revision=NULL, revision=revision+1, updated_at=clock_timestamp()
             WHERE id=v_task.id RETURNING * INTO v_task;
            v_new_revision := v_task.revision;
            v_result := jsonb_build_object('outcome','deleted','task_id',v_task.id,'new_revision',v_new_revision,
                                            'retention','archived','archived_at',v_task.archived_at);$old$, $new$            v_new_revision := v_task.revision + 1;
            DELETE FROM public.scheduled_tasks WHERE id = v_task.id;
            v_result := jsonb_build_object('outcome','deleted','task_id',v_task.id,'new_revision',v_new_revision);$new$);
    PERFORM set_config('role', pg_get_userbyid(prior.proowner), true);
    EXECUTE definition;
    PERFORM set_config('role', original_role, true);
    IF NOT EXISTS (SELECT FROM pg_proc WHERE oid = signature
        AND proowner = prior.proowner AND proacl = prior.proacl
        AND encode(sha256(convert_to(pg_get_functiondef(oid), 'UTF8')), 'hex') = target_hash) THEN
        RAISE EXCEPTION 'SCHEDULED_ARCHIVE_UPGRADE_MISMATCH';
    END IF;
END
$archive$;
