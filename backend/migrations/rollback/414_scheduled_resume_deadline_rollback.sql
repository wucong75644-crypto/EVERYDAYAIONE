-- Preserve 410's admitted changes and duplicate receipts. Run transactionally.
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '2s';
DO $resume$
DECLARE
    original_role CONSTANT text := current_setting('role');
    signature CONSTANT regprocedure := 'public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)'::regprocedure;
    source_hash CONSTANT text := '81661eb7aa97352318517e60f0ccc59bc335bb9272f3f04c10b7c6dd731d01a5';
    target_hash CONSTANT text := 'ece833e985a81a0ee942559b1a29c445c2e66b84d935c05bab9344fae0d27a49';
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
        RAISE EXCEPTION 'SCHEDULED_RESUME_PERMISSION_DRIFT';
    END IF;
    definition := pg_get_functiondef(signature);
    actual := encode(sha256(convert_to(definition, 'UTF8')), 'hex');
    IF actual = target_hash THEN RETURN; END IF;
    IF actual IS DISTINCT FROM source_hash THEN
        RAISE EXCEPTION 'SCHEDULED_RESUME_DEFINITION_DRIFT';
    END IF;
    definition := replace(definition, $old$                IF v_next_run_at IS NULL THEN
                    RAISE EXCEPTION 'SCHEDULED_TASK_RESUME_TIME_REQUIRED' USING ERRCODE = '22023';
                END IF;
                IF NOT isfinite(v_next_run_at) OR v_next_run_at <= clock_timestamp() THEN
                    RETURN jsonb_build_object('outcome','conflict','reason','resume_time_invalid');
                END IF;$old$, $new$                IF v_next_run_at IS NULL THEN
                    RAISE EXCEPTION 'SCHEDULED_TASK_RESUME_TIME_REQUIRED' USING ERRCODE = '22023';
                END IF;$new$);
    PERFORM set_config('role', pg_get_userbyid(prior.proowner), true);
    EXECUTE definition;
    PERFORM set_config('role', original_role, true);
    IF NOT EXISTS (SELECT FROM pg_proc WHERE oid = signature
        AND proowner = prior.proowner AND proacl = prior.proacl
        AND encode(sha256(convert_to(pg_get_functiondef(oid), 'UTF8')), 'hex') = target_hash) THEN
        RAISE EXCEPTION 'SCHEDULED_RESUME_UPGRADE_MISMATCH';
    END IF;
END
$resume$;
