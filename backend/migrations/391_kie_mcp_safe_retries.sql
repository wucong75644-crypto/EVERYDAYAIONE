-- Preserve each paid submission boundary before sending a retry. No legacy failed task is revived.
SET LOCAL ROLE everydayai;
ALTER TABLE public.kie_mcp_video_tasks
    ADD COLUMN attempt_number integer NOT NULL DEFAULT 1 CHECK (attempt_number BETWEEN 1 AND 3),
    ADD COLUMN attempt_history jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(attempt_history)='array'),
    ADD COLUMN retry_policy jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN failure jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN retry_stop_reason text,
    ADD COLUMN active_callback_id uuid;
UPDATE public.kie_mcp_video_tasks SET active_callback_id=id;
ALTER TABLE public.kie_mcp_video_tasks ALTER COLUMN active_callback_id SET NOT NULL;
CREATE UNIQUE INDEX kie_mcp_active_callback_id ON public.kie_mcp_video_tasks(active_callback_id);
ALTER TABLE public.kie_mcp_video_tasks DROP CONSTRAINT kie_mcp_video_tasks_state_check;
ALTER TABLE public.kie_mcp_video_tasks ADD CONSTRAINT kie_mcp_video_tasks_state_check
    CHECK (state IN ('submission_unknown','waiting','running','retry_wait','success','fail'));
RESET ROLE;
