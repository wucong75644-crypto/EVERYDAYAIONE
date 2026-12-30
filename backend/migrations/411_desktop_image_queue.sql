-- One durable order and one hold. Existing desktop RLS also scopes queue input.
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.desktop_inference
    ADD COLUMN IF NOT EXISTS image_async boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS image_input jsonb,
    ADD COLUMN IF NOT EXISTS image_due timestamptz,
    ADD COLUMN IF NOT EXISTS image_claim uuid,
    ADD COLUMN IF NOT EXISTS image_delivered_at timestamptz;
ALTER TABLE public.desktop_inference DROP CONSTRAINT IF EXISTS desktop_image_job_shape;
ALTER TABLE public.desktop_inference ADD CONSTRAINT desktop_image_job_shape CHECK (
    CASE WHEN image_async THEN
        route IN ('/api/v1/images/generations','/api/v1/images/edits')
        AND (image_due IS NOT NULL OR actual IS NOT NULL)
        AND (image_delivered_at IS NULL OR phase='confirmed')
        AND (phase = 'reserved') = (image_input IS NOT NULL)
        AND (image_input IS NULL OR jsonb_typeof(image_input) = 'object')
    ELSE image_input IS NULL AND image_due IS NULL AND image_claim IS NULL AND image_delivered_at IS NULL END
);
CREATE INDEX IF NOT EXISTS desktop_image_due ON public.desktop_inference(image_due,created_at,id)
    WHERE image_async AND image_due IS NOT NULL;
CREATE INDEX IF NOT EXISTS desktop_image_recovery ON public.desktop_inference(org_id,user_id,created_at DESC,id DESC)
    WHERE image_async AND (actual IS NULL OR (phase='confirmed' AND image_delivered_at IS NULL));
RESET ROLE;
