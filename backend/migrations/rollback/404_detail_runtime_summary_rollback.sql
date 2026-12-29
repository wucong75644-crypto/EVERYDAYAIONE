-- Only with a compatible application. Original history and execution guards remain.
SET LOCAL ROLE everydayai_owner;
DROP FUNCTION public.read_detail_plan_history(UUID,UUID,TEXT,INTEGER,INTEGER);
DROP TRIGGER detail_update_runtime_summary ON public.ecom_image_plans;
DROP FUNCTION public.refresh_detail_runtime_summary();
DROP FUNCTION public.detail_plan_projection(JSONB,JSONB);
ALTER TABLE public.ecom_image_plans DROP COLUMN detail_runtime_summary;
RESET ROLE;
