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
ALTER TABLE public.scheduled_tasks
    ADD COLUMN IF NOT EXISTS archived_at timestamptz,
    ADD COLUMN IF NOT EXISTS archived_change_id uuid;
DO $constraint$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.scheduled_tasks'::regclass
                     AND conname='scheduled_task_archive_state') THEN
        ALTER TABLE public.scheduled_tasks ADD CONSTRAINT scheduled_task_archive_state CHECK (
            (archived_at IS NULL AND archived_change_id IS NULL) OR
            (archived_at IS NOT NULL AND isfinite(archived_at) AND archived_change_id IS NOT NULL
             AND status='paused' AND NOT schedule_enabled AND next_run_at IS NULL
             AND run_token IS NULL AND retry_config_revision IS NULL));
    END IF;
END $constraint$;
CREATE OR REPLACE FUNCTION public.guard_scheduled_archive() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
BEGIN
    IF TG_TABLE_NAME='scheduled_task_deliveries' THEN
        -- Serialize new and requeued deliveries with the existing task FOR UPDATE.
        IF NEW.status IN ('pending','delivering') OR to_jsonb(NEW)#>>'{delivery_evidence,state}'='reserved' THEN
            PERFORM 1 FROM public.scheduled_tasks WHERE id=NEW.task_id AND org_id=NEW.org_id
                AND archived_at IS NULL FOR KEY SHARE;
            IF NOT FOUND THEN RAISE EXCEPTION 'SCHEDULED_TASK_ARCHIVED'; END IF;
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP='UPDATE' AND OLD.archived_at IS NOT NULL THEN
        RAISE EXCEPTION 'SCHEDULED_TASK_ARCHIVED';
    END IF;
    IF NEW.archived_at IS NOT NULL AND (TG_OP='INSERT' OR OLD.status='running' OR NOT EXISTS (
        SELECT FROM public.change_sets c WHERE c.id=NEW.archived_change_id AND c.org_id=NEW.org_id
          AND c.resource_type='scheduled_task' AND c.resource_id=NEW.id::text AND c.operation='delete'
          AND c.status='committing' AND c.base_revision=OLD.revision::text
          AND c.diff->'archive_contract_version'='1'::jsonb
    )) THEN RAISE EXCEPTION 'SCHEDULED_ARCHIVE_CHANGE_REQUIRED'; END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.guard_scheduled_archive() FROM PUBLIC;
DROP TRIGGER IF EXISTS scheduled_task_archive_guard ON public.scheduled_tasks;
CREATE TRIGGER scheduled_task_archive_guard BEFORE INSERT OR UPDATE ON public.scheduled_tasks
FOR EACH ROW EXECUTE FUNCTION public.guard_scheduled_archive();
DROP TRIGGER IF EXISTS scheduled_delivery_archive_guard ON public.scheduled_task_deliveries;
CREATE TRIGGER scheduled_delivery_archive_guard BEFORE INSERT OR UPDATE ON public.scheduled_task_deliveries
FOR EACH ROW EXECUTE FUNCTION public.guard_scheduled_archive();
RESET ROLE;
DO $archive$
DECLARE
    original_role CONSTANT text := current_setting('role');
    signature CONSTANT regprocedure := 'public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)'::regprocedure;
    source_hash CONSTANT text := '81661eb7aa97352318517e60f0ccc59bc335bb9272f3f04c10b7c6dd731d01a5';
    target_hash CONSTANT text := '2072aa3ddbc85be7182c0d9957457ffe4b45a536d58a7fac6b6036ec1b71a78b';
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
    definition := replace(definition, $old$        IF v_task.revision <> p_base_revision THEN$old$, $new$        IF v_task.archived_at IS NOT NULL THEN
            RETURN jsonb_build_object('outcome','conflict','reason','task_archived');
        END IF;
        IF v_task.revision <> p_base_revision THEN$new$);
    definition := replace(definition, $old$            v_new_revision := v_task.revision + 1;
            DELETE FROM public.scheduled_tasks WHERE id = v_task.id;
            v_result := jsonb_build_object('outcome','deleted','task_id',v_task.id,'new_revision',v_new_revision);$old$, $new$            IF v_change.diff->'archive_contract_version' IS DISTINCT FROM '1'::jsonb THEN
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
                                            'retention','archived','archived_at',v_task.archived_at);$new$);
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
