-- Stop KIE admission first. Preserve every initialized account, even if its
-- current remainder is zero: there may still be a dispatched order.
SET LOCAL ROLE everydayai_owner;
LOCK TABLE public.desktop_kie_carry IN ACCESS EXCLUSIVE MODE;
CREATE POLICY desktop_kie_rollback_check ON public.desktop_kie_carry
    FOR SELECT TO everydayai_owner USING (true);
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.desktop_kie_carry) THEN
        RAISE EXCEPTION 'KIE accounts already initialized; preserve the carry ledger';
    END IF;
END $$;
DROP TABLE public.desktop_kie_carry;
RESET ROLE;
