-- Use shared organization locks only for mapped WeCom users.
SET LOCAL ROLE everydayai_owner;
-- An out-of-order replay must never recreate a dropped function with default ACLs.
DO $$
BEGIN
    IF to_regprocedure('public.desktop_admit_wecom(uuid,text,text,text)') IS NULL THEN
        RAISE EXCEPTION 'Desktop admission function is not installed';
    END IF;
END $$;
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
    was_mapped boolean;
BEGIN
    -- Same identity lock and ordering as 116. No phone lookup, account merge or rejoin.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_wecom_userid || '::' || p_corp_id, 0));
    -- Choose once under the identity lock. An existing binding does not consume
    -- capacity. SHARE allows concurrent foreign-key checks while still preventing
    -- a concurrent organization status or corporate identity change.
    SELECT EXISTS (
        SELECT 1 FROM public.wecom_user_mappings
        WHERE corp_id = p_corp_id AND wecom_userid = p_wecom_userid
    ) INTO was_mapped;
    IF was_mapped THEN
        SELECT max_members INTO capacity FROM public.organizations
          WHERE id = p_org_id AND status = 'active' AND wecom_corp_id = p_corp_id FOR SHARE;
    ELSE
        SELECT max_members INTO capacity FROM public.organizations
          WHERE id = p_org_id AND status = 'active' AND wecom_corp_id = p_corp_id FOR UPDATE;
    END IF;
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
    -- The unlocked classification is not authorization. A binding may disappear
    -- while this transaction waits. Never create a member under a shared lock.
    IF was_mapped THEN RETURN NULL; END IF;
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
RESET ROLE;
