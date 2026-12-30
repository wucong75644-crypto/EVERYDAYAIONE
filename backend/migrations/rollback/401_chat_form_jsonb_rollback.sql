-- Stop form writers first. Only change the assignments from 247 and 250.
-- Keep the existing message rows, function identity, invoker rights and grants.
RESET ROLE;
DO $forms$
DECLARE
    message_type oid;
    target record;
    installed record;
    definition text;
BEGIN
    SELECT atttypid INTO STRICT message_type FROM pg_attribute
     WHERE attrelid = 'public.messages'::regclass AND attname = 'content' AND NOT attisdropped;
    IF message_type NOT IN ('text'::regtype, 'jsonb'::regtype) THEN
        RAISE EXCEPTION 'CHAT_FORM_UNSUPPORTED_CONTENT_TYPE';
    END IF;

    FOR target IN SELECT * FROM (VALUES
        ('public.transition_chat_form_state(uuid,uuid,text,text,text,text,jsonb,text)'::regprocedure,
         '1568f25a49aa83dbbafed5e37f874fdd', '33e7d8760338eb47e4971d37c635cfad'),
        ('public.attach_chat_form_changeset(uuid,uuid,uuid,text,uuid,text)'::regprocedure,
         'f516958094f85fc038c686e8fecea1b8', '31f51b1fcade5c3f08f3d60168180c81')
    ) AS reviewed(signature, text_body, jsonb_body)
    LOOP
        SELECT oid, pg_get_userbyid(proowner) AS owner_name, prosrc, prosecdef, proconfig,
               prolang, prorettype, proacl
          INTO STRICT installed FROM pg_proc WHERE oid = target.signature;
        IF installed.owner_name NOT IN ('everydayai', 'everydayai_owner')
           OR installed.prosecdef OR installed.proconfig IS DISTINCT FROM ARRAY['search_path=public']
           OR installed.prolang <> (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
           OR installed.prorettype <> 'jsonb'::regtype
           OR md5(installed.prosrc) IS DISTINCT FROM (CASE WHEN message_type = 'jsonb'::regtype THEN target.jsonb_body ELSE target.text_body END) THEN
            RAISE EXCEPTION 'CHAT_FORM_UNSUPPORTED_FUNCTION: %', target.signature;
        END IF;
        IF message_type = 'jsonb'::regtype THEN
            definition := replace(pg_get_functiondef(installed.oid),
                                  'SET content = v_content WHERE', 'SET content = v_content::TEXT WHERE');
            EXECUTE format('SET LOCAL ROLE %I', installed.owner_name);
            EXECUTE definition;
            RESET ROLE;
            IF NOT EXISTS (SELECT FROM pg_proc WHERE oid = installed.oid
                            AND md5(prosrc) = target.text_body
                            AND pg_get_userbyid(proowner) = installed.owner_name
                            AND proacl IS NOT DISTINCT FROM installed.proacl
                            AND NOT prosecdef AND proconfig = installed.proconfig) THEN
                RAISE EXCEPTION 'CHAT_FORM_REWRITE_FAILED: %', target.signature;
            END IF;
        END IF;
    END LOOP;
END $forms$;
