-- Transactional rollback refuses to discard existing video history.
SET LOCAL ROLE everydayai_owner;
ALTER TABLE public.desktop_inference DROP CONSTRAINT desktop_inference_route_check,
    ADD CONSTRAINT desktop_inference_route_check CHECK (route IN (
    '/api/v1/chat/completions','/api/v1/images/generations','/api/v1/images/edits','/api/v1/videos/generations'));
RESET ROLE;
