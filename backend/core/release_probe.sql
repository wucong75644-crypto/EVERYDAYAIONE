-- RC12 post-migration. One SELECT, catalogs only. Run on the approved pool connection.
WITH wrappers(entry,core,wrap_sha,direct_sha,core_sha) AS (VALUES
  ('public.claim_conversation_delivery(integer,integer)', 'public._claim_conversation_delivery_core(integer,integer)', 'd082ed6b3078b9aeb50dedb64d9c041fb523d00298557874dac0f776ab73cb71', 'a47b0325ebb84dc70c78d2c338552ab69cdec77b2b2eaca9a6a5142911aea36c', 'd8ade1f4f228c167ea1f4c504888b1e71b1cf9db0c99f88edcaa4db70a5be79b'),
  ('public.renew_conversation_delivery(uuid,uuid,integer,jsonb)', 'public._renew_conversation_delivery_core(uuid,uuid,integer,jsonb)', '9c6d26d86a16ba0bb55d9abcf809c042e7f24f853a58059a66aab916bc3b321e', '20dbe13d00a23b04f6665562340589f820177e898003d1888263b26e3dec5f16', 'd1a5096d467f1488f3e91b9f918e8410b6a33c4462a5c815effb1f1882904d1d'),
  ('public.complete_conversation_delivery(uuid,uuid,jsonb)', 'public._complete_conversation_delivery_core(uuid,uuid,jsonb)', 'd364ad393fe4332e4fed75393016fe707cac2eed0fbd50fb8431a9950b84863e', '211e2963e782089e55606b9e50d71138c70971dddec97889a044a6ea5831014f', 'f5ceab404efc5f09ec3ac27deb2e4a36e70faa02eab09e766badb9d87f14d2c8'),
  ('public.fail_conversation_delivery(uuid,uuid,text,jsonb,integer)', 'public._fail_conversation_delivery_core(uuid,uuid,text,jsonb,integer)', '9f8926175ba2c19eb3d4023a135ede0b0c6fc7419ac2559cbbdb5c61f5de3cc4', '07d997749e352a81d0549c0aff8c1efc886a0473737374cb1579530b139d08d4', '78783bf03bfb303efa02c2640e6bcb26bf600503bd0d9c21cc0f0802a847164d')
), scheduled(sig,body_md5) AS (VALUES
  ('public.refresh_scheduled_task_run_push_status(uuid)', 'f552a109c724f59e39f53fcb3c033596'),
  ('public.claim_scheduled_task_delivery(integer, integer)', '2556b8d97077109050eac649aaab223f'),
  ('public.complete_scheduled_task_delivery(uuid, uuid)', 'f804c312b2a0711ea820b6250b09ca22'),
  ('public.fail_scheduled_task_delivery(uuid, uuid, text, integer)', 'aaf0621c56aa7e6673225d6896cf73f1'),
  ('public.save_scheduled_web_delivery(uuid,uuid)', '4eeb6d4dd9b0efc4dc7a4b95b5fa84a1')
), targets(sig,sha) AS (VALUES
  ('public.transition_change_set(uuid,uuid,text,text,text,text,text,jsonb)', 'd00757a6089fdf0254cab307988c0b5f8d9372ff3b0fc77588abd1fcdda39776'),
  ('public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)', 'ece833e985a81a0ee942559b1a29c445c2e66b84d935c05bab9344fae0d27a49')
), evidence AS (
 SELECT p.*,encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') AS body_sha
 FROM pg_proc p WHERE p.oid='public.delivery_item_evidence(text,uuid,uuid,jsonb,text,jsonb,text,text,uuid)'::regprocedure
), wrap AS (
 SELECT to_regprocedure('public._assert_wecom_delivery_worker_scope()') AS helper
), adjacent AS (
 SELECT w.entry,p.oid,p.proacl,p.prosecdef,p.proowner,
  encode(sha256(convert_to(pg_get_functiondef(p.oid),'UTF8')),'hex')=CASE WHEN helper IS NULL THEN direct_sha ELSE wrap_sha END
  AND has_function_privilege(current_user,p.oid,'EXECUTE')
  AND p.proowner='everydayai'::regrole
  AND pg_function_is_visible(p.oid)
  AND CASE WHEN helper IS NULL THEN NOT p.prosecdef AND to_regprocedure(core) IS NULL ELSE
   p.prosecdef AND p.proacl::text='{everydayai=X/everydayai,everydayai_worker=X/everydayai}'
   AND EXISTS(SELECT FROM pg_proc c WHERE c.oid=to_regprocedure(core) AND NOT c.prosecdef
    AND c.proowner='everydayai'::regrole AND c.proacl::text='{everydayai=X/everydayai}'
    AND encode(sha256(convert_to(pg_get_functiondef(c.oid),'UTF8')),'hex')=core_sha)
  END AS good
 FROM wrappers w CROSS JOIN wrap JOIN pg_proc p ON p.oid=w.entry::regprocedure
), checks410 AS (
 SELECT t.sig, p.oid, p.proowner, p.proacl,
   NOT p.prosecdef AND p.proowner IN ('everydayai'::regrole,'everydayai_owner'::regrole)
   AND has_schema_privilege(p.proowner,'public','CREATE')
   AND p.proacl IS NOT NULL AND has_function_privilege('everydayai',p.oid,'EXECUTE')
   AND NOT EXISTS(SELECT FROM aclexplode(p.proacl) WHERE grantee NOT IN (p.proowner,'everydayai'::regrole)
       OR grantor<>p.proowner OR is_grantable)
   AND pg_function_is_visible(p.oid)
   AND encode(sha256(convert_to(pg_get_functiondef(p.oid),'UTF8')),'hex')=t.sha AS good
 FROM targets t JOIN pg_proc p ON p.oid=t.sig::regprocedure
), objects(stream,rel,privs) AS (VALUES
 ('conversation','public.conversation_deliveries','SELECT,UPDATE'),
 ('scheduled','public.scheduled_task_deliveries','SELECT,UPDATE'),
 ('scheduled','public.scheduled_task_runs','SELECT,UPDATE'),
 ('scheduled','public.conversations','SELECT,UPDATE'),
 ('scheduled','public.messages','SELECT,INSERT,UPDATE'),
 ('scheduled','public.org_members','SELECT'),
 ('gate410','public.change_sets','SELECT,UPDATE'),
 ('gate410','public.change_events','SELECT,INSERT'),
 ('gate410','public.change_checks','SELECT'),
 ('gate410','public.scheduled_task_change_receipts','SELECT,INSERT,UPDATE'),
 ('gate410','public.scheduled_tasks','SELECT,INSERT,UPDATE,DELETE')
), lower_acl AS (
 SELECT o.stream,o.rel,c.relrowsecurity,c.relforcerowsecurity,row_security_active(c.oid) AS active,
  pg_get_userbyid(c.relowner) AS owner,
  NOT EXISTS(SELECT FROM unnest(string_to_array(o.privs,',')) AS t(priv)
      WHERE has_table_privilege(current_user,c.oid,t.priv) IS NOT TRUE) AS good
 FROM objects o JOIN pg_class c ON c.oid=o.rel::regclass
), perms AS (
 SELECT session_user='everydayai' AND current_user='everydayai'
   AND NOT pg_has_role(current_user,'everydayai_owner','MEMBER')
   AND has_schema_privilege(current_user,'public','USAGE')
   AND EXISTS(SELECT FROM pg_roles WHERE rolname=current_user AND NOT rolsuper AND NOT rolbypassrls
      AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication) AS role_ok,
  e.proowner='everydayai'::regrole AND NOT e.prosecdef AND pg_function_is_visible(e.oid)
   AND e.body_sha='5c761a14495ba3b57b872a703cb614f47d564c418cd71927aa33880f80d89fa4' AND e.proconfig=ARRAY['search_path=pg_catalog, public']
   AND has_function_privilege(current_user,e.oid,'EXECUTE')
   AND has_function_privilege(current_user,'pg_catalog.gen_random_uuid()','EXECUTE') AS evidence_ok,
  e.proacl IS NOT NULL AND NOT EXISTS(SELECT FROM aclexplode(e.proacl) WHERE grantee<>e.proowner OR is_grantable OR grantor<>e.proowner)
   AND NOT has_function_privilege('everydayai_worker',e.oid,'EXECUTE')
   AND NOT has_function_privilege('everydayai_runtime',e.oid,'EXECUTE')
   AND NOT has_function_privilege('everydayai_wecom_runtime',e.oid,'EXECUTE')
   AND NOT has_function_privilege('everydayai_sync',e.oid,'EXECUTE') AS boundary_ok,
  (SELECT count(*)=4 AND bool_and(good IS TRUE) FROM adjacent)
   AND has_function_privilege(current_user,'public.uuid_generate_v4()','EXECUTE')
   AND (helper IS NULL OR EXISTS(SELECT FROM pg_proc p WHERE p.oid=helper AND p.proowner='everydayai'::regrole
    AND p.proacl::text='{everydayai=X/everydayai}'
    AND encode(sha256(convert_to(pg_get_functiondef(p.oid),'UTF8')),'hex')='c58817069440819f6b6cd5ba9947687b0c2e9881915dd98c3dbab3f602da2d02')) AS conversation_rpc,
  (SELECT count(*)=5 AND bool_and((p.proowner='everydayai'::regrole AND NOT p.prosecdef
     AND p.proconfig=ARRAY['search_path=public'] AND md5(p.prosrc)=s.body_md5
     AND pg_function_is_visible(p.oid) AND has_function_privilege(current_user,p.oid,'EXECUTE')) IS TRUE)
   FROM scheduled s JOIN pg_proc p ON p.oid=s.sig::regprocedure) AS scheduled_rpc,
  (SELECT count(*)=2 AND bool_and(good IS TRUE) FROM checks410) AS rpc410,
  helper IS NOT NULL AS wrapped
 FROM evidence e CROSS JOIN wrap
), v AS (
 SELECT perms.*,
  conversation_rpc AND evidence_ok AND (SELECT count(*)=1 AND bool_and(good) FROM lower_acl WHERE stream='conversation') AS conversation_ok,
  scheduled_rpc AND evidence_ok AND (SELECT count(*)=5 AND bool_and(good) FROM lower_acl WHERE stream='scheduled') AS scheduled_ok,
  rpc410 AND (SELECT count(*)=5 AND bool_and(good) FROM lower_acl WHERE stream='gate410') AS gate410_ok
 FROM perms
)
SELECT to_jsonb(v) || jsonb_build_object(
 'database',current_database(),'session_user',session_user,'current_user',current_user,
 'backend_pid',pg_backend_pid(),'db_oid',(SELECT oid::bigint FROM pg_database WHERE datname=current_database()),
 'started',floor(extract(epoch FROM pg_postmaster_start_time()))::bigint,
 'observed_at',floor(extract(epoch FROM clock_timestamp()))::bigint,
 'tables',(SELECT jsonb_object_agg(rel,to_jsonb(l)-'rel') FROM lower_acl l),
 'ok',(role_ok AND conversation_ok AND scheduled_ok AND gate410_ok AND boundary_ok) IS TRUE)
FROM v;
