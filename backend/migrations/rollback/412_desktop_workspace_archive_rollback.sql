-- Stop writers first. Never lose a pending retry, or remove any assets or receipts.
SET LOCAL ROLE everydayai_owner;
SET LOCAL app.access_kind = 'worker';
LOCK TABLE public.desktop_inference IN ACCESS EXCLUSIVE MODE;
SET LOCAL ROLE everydayai;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.desktop_inference WHERE archive_due_at IS NOT NULL
               OR (archive_attempts>0 AND archived_at IS NULL)) THEN
        RAISE EXCEPTION 'Workspace archive retries pending';
    END IF;
END $$;
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.desktop_inference DROP COLUMN archive_due_at,
    DROP COLUMN archive_attempts, DROP COLUMN archived_at;
RESET ROLE;
