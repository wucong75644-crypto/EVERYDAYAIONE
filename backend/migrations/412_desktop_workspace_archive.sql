-- The original order owns its archive retry state. Existing and disabled orders stay NULL.
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.desktop_inference
    ADD COLUMN IF NOT EXISTS archive_due_at timestamptz,
    ADD COLUMN IF NOT EXISTS archive_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS archived_at timestamptz;
CREATE INDEX IF NOT EXISTS xl_workspace_archive_due ON public.desktop_inference(archive_due_at,id)
    WHERE archive_due_at IS NOT NULL;
RESET ROLE;
