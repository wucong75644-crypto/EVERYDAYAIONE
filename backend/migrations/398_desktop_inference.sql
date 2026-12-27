-- Same transient column grants as 279. Preserve any pre-existing REFERENCES.
RESET ROLE;
SET LOCAL ROLE everydayai;
DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['organizations', 'users', 'credit_transactions'] LOOP
        IF NOT has_column_privilege('everydayai_owner', 'public.' || target, 'id', 'REFERENCES') THEN
            EXECUTE format('GRANT REFERENCES (id) ON public.%I TO everydayai_owner', target);
            PERFORM set_config('xl_grant.' || target, 'temporary', true);
        ELSE
            PERFORM set_config('xl_grant.' || target, 'existing', true);
        END IF;
    END LOOP;
END $$;
RESET ROLE;
-- Request identifiers are desktop operation IDs, not website tasks.
SET LOCAL ROLE everydayai_owner;
CREATE TABLE IF NOT EXISTS public.desktop_inference (
    id uuid PRIMARY KEY,
    org_id uuid NOT NULL REFERENCES public.organizations(id),
    user_id uuid NOT NULL REFERENCES public.users(id),
    route text NOT NULL CHECK(route IN ('/api/v1/chat/completions','/api/v1/images/generations','/api/v1/images/edits')),
    key_hash text NOT NULL CHECK(length(key_hash)=64),
    payload_hash text NOT NULL CHECK(length(payload_hash)=64),
    task_hash text CHECK(length(task_hash)=64),
    alias text NOT NULL,
    model_id text NOT NULL,
    price_version text NOT NULL,
    maximum integer NOT NULL CHECK(maximum>0),
    actual integer CHECK(actual BETWEEN 0 AND maximum),
    usage jsonb NOT NULL DEFAULT '{}',
    tx_id uuid NOT NULL UNIQUE REFERENCES public.credit_transactions(id) DEFERRABLE INITIALLY DEFERRED,
    provider_id text,
    phase text NOT NULL CHECK(phase IN ('reserved','submitting','accepted','unknown','confirmed','refunded')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(org_id,user_id,route,key_hash),
    CHECK ((phase IN ('confirmed','refunded'))=(actual IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS xl_image_provider ON public.desktop_inference(provider_id)
 WHERE provider_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS xl_unsettled ON public.desktop_inference(updated_at)
 WHERE actual IS NULL;
REVOKE ALL ON public.desktop_inference FROM PUBLIC, everydayai;
ALTER TABLE public.desktop_inference ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.desktop_inference FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS desktop_scope ON public.desktop_inference;
DROP POLICY IF EXISTS desktop_insert ON public.desktop_inference;
DROP POLICY IF EXISTS desktop_update ON public.desktop_inference;
CREATE POLICY desktop_scope ON public.desktop_inference FOR SELECT TO everydayai USING (
  current_setting('app.access_kind',true)='worker' OR
  (org_id::text=current_setting('app.org_id',true) AND
   (user_id::text=current_setting('app.actor_user_id',true) OR
    current_setting('app.access_kind',true)='runtime_admin'))
);
CREATE POLICY desktop_insert ON public.desktop_inference FOR INSERT TO everydayai WITH CHECK (
  current_setting('app.access_kind',true)='runtime'
  AND org_id::text=current_setting('app.org_id',true)
  AND user_id::text=current_setting('app.actor_user_id',true)
);
CREATE POLICY desktop_update ON public.desktop_inference FOR UPDATE TO everydayai USING (
  current_setting('app.access_kind',true)='worker' OR
  (current_setting('app.access_kind',true)='runtime'
   AND org_id::text=current_setting('app.org_id',true)
   AND user_id::text=current_setting('app.actor_user_id',true))
);

GRANT SELECT, INSERT, UPDATE ON public.desktop_inference TO everydayai;
RESET ROLE;
SET LOCAL ROLE everydayai;
DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['organizations', 'users', 'credit_transactions'] LOOP
        IF current_setting('xl_grant.' || target) = 'temporary' THEN
            EXECUTE format('REVOKE REFERENCES (id) ON public.%I FROM everydayai_owner', target);
        END IF;
    END LOOP;
END $$;
RESET ROLE;
