-- Disable new attempts and drain application workers first. Preserve all revocation evidence.
SET LOCAL ROLE everydayai;
SELECT set_config('app.access_kind','authorization',true);
UPDATE public.desktop_attempts SET terminal_at=clock_timestamp() WHERE terminal_at IS NULL;
UPDATE public.desktop_sessions SET revoked_at=clock_timestamp() WHERE revoked_at IS NULL;
SET LOCAL ROLE everydayai_owner;
DROP POLICY IF EXISTS desktop_auth ON public.desktop_sessions;
DROP POLICY IF EXISTS desktop_auth ON public.desktop_spent_refresh;
DROP POLICY IF EXISTS desktop_auth ON public.desktop_attempts;
RESET ROLE;
