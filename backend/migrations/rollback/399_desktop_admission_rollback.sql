-- Disable desktop provisioning first. Retain approvals, removals, used grants and account history.
SET LOCAL ROLE everydayai_owner;
DROP FUNCTION IF EXISTS public.desktop_admit_wecom(uuid,text,text,text);
RESET ROLE;
