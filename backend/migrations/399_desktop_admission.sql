-- Same transient column grants as 279. Preserve any pre-existing REFERENCES.
RESET ROLE;
SET LOCAL ROLE everydayai;
DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['organizations'] LOOP
        IF NOT has_column_privilege('everydayai_owner', 'public.' || target, 'id', 'REFERENCES') THEN
            EXECUTE format('GRANT REFERENCES (id) ON public.%I TO everydayai_owner', target);
            PERFORM set_config('xl_grant.' || target, 'temporary', true);
        ELSE
            PERFORM set_config('xl_grant.' || target, 'existing', true);
        END IF;
    END LOOP;
END $$;
RESET ROLE;
-- Only a trusted roster import may issue an unused approval after checking removal history.
-- No automatic backfill. A consumed approval survives membership and account deletion.
SET LOCAL ROLE everydayai_owner;
CREATE TABLE IF NOT EXISTS public.desktop_wecom_admissions (
    org_id uuid NOT NULL REFERENCES public.organizations(id),
    corp_id text NOT NULL CHECK (btrim(corp_id) <> ''),
    wecom_userid text NOT NULL CHECK (btrim(wecom_userid) <> ''),
    approval_ref text NOT NULL CHECK (btrim(approval_ref) <> ''),
    approved_at timestamptz NOT NULL,
    removal_history_checked_at timestamptz NOT NULL,
    removed_at timestamptz,
    consumed_by uuid,
    PRIMARY KEY (org_id, corp_id, wecom_userid)
);
REVOKE ALL ON public.desktop_wecom_admissions FROM PUBLIC, everydayai;
ALTER TABLE public.desktop_wecom_admissions ENABLE ROW LEVEL SECURITY;
-- Roster changes require separate privileged administration. Runtime may
-- only read and consume an existing approval within an authorization scope.
ALTER TABLE public.desktop_wecom_admissions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS roster_authorization ON public.desktop_wecom_admissions;
DROP POLICY IF EXISTS roster_consume ON public.desktop_wecom_admissions;
CREATE POLICY roster_authorization ON public.desktop_wecom_admissions
    FOR SELECT TO everydayai USING (current_setting('app.access_kind',true)='authorization'
        AND org_id::text=current_setting('app.org_id',true));
CREATE POLICY roster_consume ON public.desktop_wecom_admissions
    FOR UPDATE TO everydayai USING (current_setting('app.access_kind',true)='authorization'
        AND org_id::text=current_setting('app.org_id',true))
    WITH CHECK (consumed_by IS NOT NULL AND removed_at IS NULL);
CREATE OR REPLACE FUNCTION public.desktop_roster_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog,public AS $$
BEGIN
    IF current_user='everydayai' AND (OLD.consumed_by IS NOT NULL OR
        (to_jsonb(OLD)-'consumed_by') IS DISTINCT FROM (to_jsonb(NEW)-'consumed_by')) THEN
        RAISE EXCEPTION 'Desktop approvals require independent roster administration';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS desktop_guard ON public.desktop_wecom_admissions;
CREATE TRIGGER desktop_guard BEFORE UPDATE ON public.desktop_wecom_admissions
    FOR EACH ROW EXECUTE FUNCTION public.desktop_roster_guard();

CREATE OR REPLACE FUNCTION public.desktop_admit_wecom(
    p_org_id uuid, p_corp_id text, p_wecom_userid text, p_attempt_hash text
) RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public
SET lock_timeout = '3s'
AS $$
DECLARE
    approval public.desktop_wecom_admissions%ROWTYPE;
    uid uuid;
    result jsonb;
    capacity integer;
    deadline timestamptz;
BEGIN
    -- Same identity lock and ordering as 116. No phone lookup, account merge or rejoin.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_wecom_userid || '::' || p_corp_id, 0));
    SELECT max_members INTO capacity FROM public.organizations
      WHERE id = p_org_id AND status = 'active' AND wecom_corp_id = p_corp_id FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    -- 400 is required at runtime. Serialize cancellation and admission.
    SELECT expires_at INTO deadline FROM public.desktop_attempts
      WHERE attempt_hash=p_attempt_hash AND org_id=p_org_id
        AND terminal_at IS NULL AND expires_at>clock_timestamp() FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT * INTO approval FROM public.desktop_wecom_admissions
      WHERE org_id = p_org_id AND corp_id = p_corp_id AND wecom_userid = p_wecom_userid FOR UPDATE;
    IF deadline<=clock_timestamp() OR approval.removed_at IS NOT NULL THEN RETURN NULL; END IF;

    BEGIN
        SELECT user_id INTO STRICT uid FROM public.wecom_user_mappings
         WHERE corp_id = p_corp_id AND wecom_userid = p_wecom_userid FOR SHARE;
    EXCEPTION WHEN too_many_rows THEN RETURN NULL;
              WHEN no_data_found THEN uid := NULL;
    END;
    IF uid IS NOT NULL THEN
        IF approval.consumed_by IS NOT NULL AND approval.consumed_by <> uid THEN RETURN NULL; END IF;
        PERFORM 1 FROM public.users u JOIN public.org_members m ON m.user_id = u.id
          WHERE u.id = uid AND m.org_id = p_org_id AND u.status = 'active'
            AND m.status = 'active' FOR SHARE OF u, m;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF approval.org_id IS NOT NULL AND approval.consumed_by IS NULL THEN
            UPDATE public.desktop_wecom_admissions SET consumed_by = uid
              WHERE org_id = p_org_id AND corp_id = p_corp_id AND wecom_userid = p_wecom_userid;
        END IF;
        RETURN uid;
    END IF;
    IF approval.org_id IS NULL OR approval.consumed_by IS NOT NULL OR
       approval.approved_at > now() OR approval.removal_history_checked_at < approval.approved_at OR
       approval.removal_history_checked_at > now() OR capacity IS NULL OR
       (SELECT count(*) FROM public.org_members WHERE org_id = p_org_id) >= capacity
    THEN RETURN NULL; END IF;
    result := public.wecom_get_or_create_user(p_wecom_userid, p_corp_id, p_org_id, 'oauth', '企业微信员工');
    IF (result->>'is_new')::boolean IS NOT TRUE THEN RAISE EXCEPTION 'Unexpected desktop mapping'; END IF;
    uid := (result->>'user_id')::uuid;
    INSERT INTO public.org_members (org_id, user_id, role, status)
        VALUES (p_org_id, uid, 'member', 'active');
    UPDATE public.desktop_wecom_admissions SET consumed_by = uid
      WHERE org_id = p_org_id AND corp_id = p_corp_id AND wecom_userid = p_wecom_userid;
    IF deadline<=clock_timestamp() THEN
        RAISE EXCEPTION 'Expired desktop attempt';
    END IF;
    RETURN uid;
END;
$$;
REVOKE ALL ON FUNCTION public.desktop_admit_wecom(uuid,text,text,text) FROM PUBLIC, everydayai;

GRANT SELECT, UPDATE(consumed_by) ON public.desktop_wecom_admissions TO everydayai;
GRANT EXECUTE ON FUNCTION public.desktop_admit_wecom(uuid,text,text,text) TO everydayai;
REVOKE ALL ON FUNCTION public.desktop_roster_guard() FROM PUBLIC;
RESET ROLE;
SET LOCAL ROLE everydayai;
DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['organizations'] LOOP
        IF current_setting('xl_grant.' || target) = 'temporary' THEN
            EXECUTE format('REVOKE REFERENCES (id) ON public.%I FROM everydayai_owner', target);
        END IF;
    END LOOP;
END $$;
RESET ROLE;
