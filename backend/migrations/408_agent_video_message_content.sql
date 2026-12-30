-- Stop video writers, callbacks and recovery before this transaction.
-- Validate the full 357 definition, including defaults, attributes and search path.
-- Legacy TEXT already uses the reviewed assignment. No data or ledger changes.
RESET ROLE;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL lock_timeout = '5s';
LOCK TABLE public.messages IN ACCESS SHARE MODE;
DO $video$
DECLARE
    signature CONSTANT regprocedure := 'public.publish_agent_video(uuid,jsonb,text,text,boolean,uuid)'::regprocedure;
    legacy CONSTANT text := '98052ce5f960bfa588687a6a5811f0d6539377a8aa6687f15556f5b37a4c0e1a';
    expected CONSTANT text := '98052ce5f960bfa588687a6a5811f0d6539377a8aa6687f15556f5b37a4c0e1a';
    target CONSTANT text := 'c6637728f5f70b52a6e4b24dc1de3c664c0bfc5707c195e8c2eb28e298c7891c';
    content_type oid;
    installed pg_proc%ROWTYPE;
    definition text;
BEGIN
    SELECT atttypid INTO STRICT content_type FROM pg_attribute
     WHERE attrelid = 'public.messages'::regclass AND attname = 'content' AND NOT attisdropped;
    IF content_type NOT IN ('text'::regtype, 'jsonb'::regtype) THEN
        RAISE EXCEPTION 'AGENT_VIDEO_UNSUPPORTED_CONTENT_TYPE';
    END IF;

    SELECT * INTO STRICT installed FROM pg_proc
     WHERE pronamespace = 'public'::regnamespace AND proname = 'publish_agent_video';
    definition := pg_get_functiondef(signature);
    IF installed.oid <> signature OR installed.proowner <> 'everydayai_owner'::regrole
       OR encode(sha256(convert_to(definition, 'UTF8')), 'hex') IS DISTINCT FROM
          (CASE WHEN content_type = 'text'::regtype THEN legacy ELSE expected END)
       OR cardinality(installed.proacl) IS DISTINCT FROM 3
       OR (SELECT count(DISTINCT grantee) FROM aclexplode(installed.proacl)
            WHERE grantor = installed.proowner AND privilege_type = 'EXECUTE' AND NOT is_grantable
              AND grantee IN (installed.proowner, 'everydayai'::regrole, 'everydayai_worker'::regrole)) <> 3 THEN
        RAISE EXCEPTION 'AGENT_VIDEO_UNSUPPORTED_PUBLICATION_FUNCTION';
    END IF;

    IF content_type = 'jsonb'::regtype THEN
        definition := replace(definition, 'SET content=p_content::text,status=', 'SET content=p_content,status=');
        SET LOCAL ROLE everydayai_owner;
        EXECUTE definition;
        RESET ROLE;
        -- Rendered defaults are checked above and below. Ignore only parser offsets.
        IF NOT EXISTS (
            SELECT FROM pg_proc p WHERE p.oid = installed.oid
             AND encode(sha256(convert_to(pg_get_functiondef(p.oid), 'UTF8')), 'hex') = target
             AND to_jsonb(p) - 'prosrc' - 'proargdefaults'
                 = to_jsonb(installed) - 'prosrc' - 'proargdefaults'
        ) THEN
            RAISE EXCEPTION 'AGENT_VIDEO_PUBLICATION_REWRITE_FAILED';
        END IF;
    END IF;
END $video$;
