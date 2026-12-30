-- A KIE point equals one employee credit. Carry fractions across the employee's
-- KIE chats in this organization without changing the integer wallet schema.
SET LOCAL ROLE everydayai_owner;
CREATE TABLE IF NOT EXISTS public.desktop_kie_carry (
    org_id uuid NOT NULL,
    user_id uuid NOT NULL,
    carry_micros integer NOT NULL DEFAULT 0 CHECK (carry_micros BETWEEN 0 AND 999999),
    PRIMARY KEY (org_id, user_id)
);
REVOKE ALL ON public.desktop_kie_carry FROM PUBLIC, everydayai;
ALTER TABLE public.desktop_kie_carry ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.desktop_kie_carry FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS desktop_kie_owner ON public.desktop_kie_carry;
CREATE POLICY desktop_kie_owner ON public.desktop_kie_carry TO everydayai
    USING (current_setting('app.access_kind', true) = 'runtime'
        AND org_id::text = current_setting('app.org_id', true)
        AND user_id::text = current_setting('app.actor_user_id', true));
GRANT SELECT, INSERT, UPDATE (carry_micros) ON public.desktop_kie_carry TO everydayai;
RESET ROLE;
