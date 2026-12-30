-- Refuse to lose reservations, completion cleanup or the original replay contract.
SET LOCAL ROLE everydayai_owner;
LOCK TABLE public.desktop_inference IN ACCESS EXCLUSIVE MODE;
ALTER TABLE public.desktop_inference ADD CONSTRAINT desktop_image_queue_empty CHECK (NOT image_async);
ALTER TABLE public.desktop_inference DROP CONSTRAINT desktop_image_queue_empty,
    DROP CONSTRAINT desktop_image_job_shape,
    DROP COLUMN image_delivered_at, DROP COLUMN image_claim, DROP COLUMN image_due, DROP COLUMN image_input, DROP COLUMN image_async;
RESET ROLE;
