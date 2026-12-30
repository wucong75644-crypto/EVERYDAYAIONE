-- 409: Isolated, disposable schema rehearsal only. Never resume writes on the legacy definition.
-- Execute as one transaction with writers stopped. Leave the Web mirror, ACLs and owner intact.
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '2s';
DO $channel$
DECLARE
    signature CONSTANT regprocedure := 'public.create_actor_terminal_delivery()'::regprocedure;
    saved_role CONSTANT text := current_setting('role');
    installed pg_proc%ROWTYPE;
BEGIN
    IF session_user <> 'dev_admin' OR current_database() !~ '^check_[0-9a-f]{24}$' THEN
        RAISE EXCEPTION 'ACTOR_CHANNEL_REHEARSAL_ONLY';
    END IF;
    LOCK TABLE public.tasks IN SHARE ROW EXCLUSIVE MODE;
    SELECT * INTO STRICT installed FROM pg_proc WHERE oid = signature;
    IF installed.proowner <> 'everydayai'::regrole
       OR (installed.proacl IS NOT NULL AND installed.proacl <> acldefault('f', installed.proowner))
       OR encode(sha256(convert_to(pg_get_functiondef(signature), 'UTF8')), 'hex')
          IS DISTINCT FROM '19ef33a97fef22996432d29ee99dd189c3ae787b921fe9fc46ffb1b06625788c'
       OR NOT EXISTS (
           SELECT FROM pg_trigger WHERE tgrelid = 'public.tasks'::regclass
             AND tgname = 'tasks_actor_terminal_delivery_trigger'
             AND tgfoid = signature AND tgenabled = 'O' AND NOT tgisinternal
             AND pg_get_triggerdef(oid) = 'CREATE TRIGGER tasks_actor_terminal_delivery_trigger AFTER UPDATE OF status ON public.tasks FOR EACH ROW EXECUTE FUNCTION create_actor_terminal_delivery()'
       ) THEN
        RAISE EXCEPTION 'ACTOR_TERMINAL_DELIVERY_DRIFT';
    END IF;
    SET LOCAL ROLE everydayai;
    CREATE OR REPLACE FUNCTION public.create_actor_terminal_delivery()
    RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = public
    AS $body$
DECLARE
    v_channel TEXT;
BEGIN
    IF NEW.status NOT IN ('completed', 'failed')
       OR OLD.status IS NOT DISTINCT FROM NEW.status
       OR NOT (NEW.delivery_context @> '{"actor": true}'::JSONB) THEN
        RETURN NEW;
    END IF;

    v_channel := NEW.delivery_context->>'channel';
    IF v_channel <> 'wecom' THEN
        RETURN NEW;
    END IF;

    INSERT INTO conversation_deliveries(
        task_id, channel, delivery_kind, target_context
    ) VALUES (
        NEW.id, v_channel, 'assistant_terminal', NEW.delivery_context
    )
    ON CONFLICT (task_id, channel, delivery_kind) DO NOTHING;
    RETURN NEW;
END;
$body$;
    PERFORM set_config('role', saved_role, true);
    IF NOT EXISTS (
        SELECT FROM pg_proc p WHERE p.oid = signature
          AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') = 'a5b9d50aa267f4249785f5957661f308e46416e26c3a955951b91f981bc72da6'
          AND to_jsonb(p) - 'prosrc' = to_jsonb(installed) - 'prosrc'
    ) THEN
        RAISE EXCEPTION 'ACTOR_TERMINAL_DELIVERY_REWRITE_FAILED';
    END IF;
END $channel$;
