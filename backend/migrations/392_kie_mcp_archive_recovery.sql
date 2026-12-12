SET LOCAL ROLE everydayai;
ALTER TABLE public.kie_mcp_video_tasks ADD COLUMN archive_recovery jsonb NOT NULL DEFAULT '{}';
RESET ROLE;
