-- Stop image writers and recovery first. Preserve existing rows and pending jobs.
-- Only replace the reviewed assignment from 299. Legacy TEXT databases already match.
RESET ROLE;
DO $image$
DECLARE
    signature CONSTANT regprocedure := 'public.publish_chat_image_result(uuid,jsonb,text,text,boolean,uuid)'::regprocedure;
    content_type oid;
    installed pg_proc%ROWTYPE;
    arguments text;
    definition text;
BEGIN
    SELECT atttypid INTO STRICT content_type FROM pg_attribute
     WHERE attrelid = 'public.messages'::regclass AND attname = 'content' AND NOT attisdropped;
    IF content_type NOT IN ('text'::regtype, 'jsonb'::regtype) THEN
        RAISE EXCEPTION 'CHAT_IMAGE_UNSUPPORTED_CONTENT_TYPE';
    END IF;

    SELECT * INTO STRICT installed FROM pg_proc WHERE oid = signature;
    arguments := pg_get_function_arguments(signature);
    IF installed.proowner <> 'everydayai_owner'::regrole
       OR installed.prosecdef OR installed.prokind <> 'f' OR installed.proretset
       OR installed.provolatile <> 'v' OR installed.proisstrict OR installed.proleakproof
       OR installed.proparallel <> 'u' OR installed.prorettype <> 'jsonb'::regtype
       OR installed.prolang <> (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')
       OR installed.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, public']
       OR arguments IS DISTINCT FROM $args$p_task_id uuid, p_content jsonb, p_status text, p_error text DEFAULT ''::text, p_platform_pays boolean DEFAULT false, p_org_id uuid DEFAULT NULL::uuid$args$
       OR md5(installed.prosrc) IS DISTINCT FROM
          (CASE WHEN content_type = 'text'::regtype THEN '04e608da723d4aef67f57ddfba87fe18'
                ELSE '04e608da723d4aef67f57ddfba87fe18' END)
       OR cardinality(installed.proacl) IS DISTINCT FROM 3
       OR (SELECT count(DISTINCT grantee) FROM aclexplode(installed.proacl)
            WHERE grantor = installed.proowner AND privilege_type = 'EXECUTE' AND NOT is_grantable
              AND grantee IN (installed.proowner, 'everydayai'::regrole, 'everydayai_worker'::regrole)) <> 3 THEN
        RAISE EXCEPTION 'CHAT_IMAGE_UNSUPPORTED_PUBLICATION_FUNCTION';
    END IF;

    IF content_type = 'jsonb'::regtype THEN
        definition := replace(pg_get_functiondef(signature),
                              'SET content=p_content::TEXT,status=', 'SET content=p_content,status=');
        SET LOCAL ROLE everydayai_owner;
        EXECUTE definition;
        RESET ROLE;
        -- The parser records source offsets in proargdefaults. Compare rendered defaults instead.
        IF NOT EXISTS (
            SELECT FROM pg_proc p WHERE p.oid = installed.oid
             AND md5(p.prosrc) = '59690e9cf9218069438f47e18e40d516'
             AND pg_get_function_arguments(p.oid) = arguments
             AND to_jsonb(p) - 'prosrc' - 'proargdefaults'
                 = to_jsonb(installed) - 'prosrc' - 'proargdefaults'
        ) THEN
            RAISE EXCEPTION 'CHAT_IMAGE_PUBLICATION_REWRITE_FAILED';
        END IF;
    END IF;
END $image$;
