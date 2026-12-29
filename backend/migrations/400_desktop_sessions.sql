-- Redis carries temporary challenges only. PG records admission, spend and revocation.
SET LOCAL ROLE everydayai_owner;
CREATE TABLE IF NOT EXISTS public.desktop_attempts (
    attempt_hash text PRIMARY KEY CHECK(length(attempt_hash)=64),
    org_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    terminal_at timestamptz,
    owner_hash text CHECK(length(owner_hash)=64)
);
CREATE TABLE IF NOT EXISTS public.desktop_sessions (
    session_id text PRIMARY KEY,
    attempt_hash text UNIQUE NOT NULL REFERENCES public.desktop_attempts(attempt_hash),
    org_id uuid NOT NULL,
    user_id uuid NOT NULL,
    access_hash text NOT NULL CHECK(length(access_hash)=64),
    refresh_hash text NOT NULL CHECK(length(refresh_hash)=64),
    access_until timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK(expires_at >= access_until),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS desktop_user_sessions ON public.desktop_sessions(org_id,user_id);
CREATE TABLE IF NOT EXISTS public.desktop_spent_refresh (
    session_id text REFERENCES public.desktop_sessions(session_id) ON DELETE CASCADE,
    refresh_hash text CHECK(length(refresh_hash)=64),
    access_hash text NOT NULL CHECK(length(access_hash)=64),
    PRIMARY KEY(session_id,refresh_hash)
);
DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['desktop_attempts','desktop_sessions','desktop_spent_refresh'] LOOP
        EXECUTE format('REVOKE ALL ON public.%I FROM PUBLIC, everydayai',target);
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY',target);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY',target);
        EXECUTE format('DROP POLICY IF EXISTS desktop_auth ON public.%I',target);
        EXECUTE format('CREATE POLICY desktop_auth ON public.%I TO everydayai
            USING (current_setting(''app.access_kind'', true) = ''authorization'')
            WITH CHECK (current_setting(''app.access_kind'', true) = ''authorization'')',target);
    END LOOP;
END;
$$;

GRANT SELECT, INSERT, UPDATE ON public.desktop_sessions, public.desktop_attempts TO everydayai;
GRANT SELECT, INSERT ON public.desktop_spent_refresh TO everydayai;
RESET ROLE;
