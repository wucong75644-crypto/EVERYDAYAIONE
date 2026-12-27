-- Refuse to erase financial or replay evidence. Roll back the application first.
SET LOCAL ROLE everydayai_owner;
SET LOCAL app.access_kind = 'worker';
DO $$
BEGIN
 IF to_regclass('public.desktop_inference') IS NOT NULL THEN
    LOCK TABLE public.desktop_inference IN ACCESS EXCLUSIVE MODE;
    SET LOCAL ROLE everydayai;
    IF EXISTS (SELECT 1 FROM public.desktop_inference) THEN
       RAISE EXCEPTION 'Retain desktop accounting history';
    END IF;
    SET LOCAL ROLE everydayai_owner;
    DROP TABLE public.desktop_inference;
 END IF;
END $$;
RESET ROLE;
