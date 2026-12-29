-- 409: Only explicit WeCom Actor terminals may enqueue a delivery. Leave historical tasks untouched.
-- Execute as one transaction with writers stopped. Leave the Web mirror, ACLs and owner intact.
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '2s';
DO $channel$
DECLARE
    signature CONSTANT regprocedure := 'public.create_actor_terminal_delivery()'::regprocedure;
    saved_role CONSTANT text := current_setting('role');
    installed pg_proc%ROWTYPE;
BEGIN
    LOCK TABLE public.tasks IN SHARE ROW EXCLUSIVE MODE;
    SELECT * INTO STRICT installed FROM pg_proc WHERE oid = signature;
    IF installed.proowner <> 'everydayai'::regrole
       OR (installed.proacl IS NOT NULL AND installed.proacl <> acldefault('f', installed.proowner))
       OR encode(sha256(convert_to(pg_get_functiondef(signature), 'UTF8')), 'hex')
          IS DISTINCT FROM '06458ed1c66405ab9a4a9cc2bd84970b29895e0302fab75de312acc24bf89a82'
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
       OR (NEW.delivery_context @> '{"actor": true, "channel": "wecom"}'::JSONB) IS NOT TRUE THEN
        RETURN NEW;
    END IF;

    v_channel := NEW.delivery_context->>'channel';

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
          AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') = '458d2a43122407e719011682ceaa7d8afa24300f8339ad6de1861f16a31c93fc'
          AND to_jsonb(p) - 'prosrc' = to_jsonb(installed) - 'prosrc'
    ) THEN
        RAISE EXCEPTION 'ACTOR_TERMINAL_DELIVERY_REWRITE_FAILED';
    END IF;
END $channel$;
