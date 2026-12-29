-- psql -X -v ON_ERROR_STOP=1 -f preflight.sql
-- Aggregate evidence only. Run on a consistent snapshot, again after
-- draining writers, and on the restored copy. Never use this as a write gate.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '15s';
SET LOCAL lock_timeout = '2s';
SELECT now() AS observed_at, current_database(), pg_is_in_recovery();
SELECT migration_path, checksum, applied_at FROM deployment_schema_migrations
 WHERE migration_path ~ '(^|/)(395|396)_' ORDER BY applied_at;
SELECT tgname, tgenabled, tgrelid::regclass, md5(pg_get_triggerdef(oid))
 FROM pg_trigger WHERE tgname IN ('task_image_evidence_guard','task_evidence_guard');
SELECT oid::regprocedure, md5(pg_get_functiondef(oid)) FROM pg_proc
 WHERE pronamespace='public'::regnamespace AND proname IN
 ('adopt_agent_task_followup','guard_agent_call_evidence','agent_task_direct_extension_valid',
 'agent_task_direct_records_valid','agent_task_call_shape','agent_media_decision_items');
-- Rounded down before both migrations to include transactions crossing the release.
\set cutoff '2026-12-26 11:56:15+08'
SELECT type,status,created_at>=:'cutoff' AS new_task,count(*),
 count(*) FILTER (WHERE lease_expires_at>now()) AS live_leases,
 count(external_task_id),sum(credits_locked),sum(credits_used)
 FROM tasks WHERE created_at>=:'cutoff' OR completed_at>=:'cutoff'
 OR status NOT IN ('completed','failed','cancelled') GROUP BY 1,2,3 ORDER BY 1,2,3;
SELECT i.status,t.status,count(*) FROM tool_invocations i LEFT JOIN tasks t ON t.id=i.task_id
 WHERE i.updated_at>=:'cutoff' OR i.status IN ('running','uncertain') GROUP BY 1,2 ORDER BY 1,2;
SELECT c.status,c.type,t.type,t.status,count(*),sum(c.amount),
 count(*) FILTER (WHERE c.expires_at>now()) AS unexpired
 FROM credit_transactions c LEFT JOIN tasks t ON t.id=c.task_id
 WHERE c.created_at>=:'cutoff' OR c.confirmed_at>=:'cutoff' OR c.status='pending'
 GROUP BY 1,2,3,4 ORDER BY 1,2,3,4;
SELECT status,safe_point,count(*),count(*) FILTER (WHERE state ? '_task_resume_attempt'),
 count(*) FILTER (WHERE state ? '_inline_media_action')
 FROM conversation_turn_checkpoints WHERE updated_at>=:'cutoff' GROUP BY 1,2 ORDER BY 1,2;
SELECT count(*) AS changed_roots FROM agent_task_states WHERE updated_at>=:'cutoff';
SELECT op->>'status' AS operation_state,count(*) FROM agent_task_states s
 CROSS JOIN LATERAL jsonb_array_elements(s.state->'operations') op
 WHERE updated_at>=:'cutoff' GROUP BY 1 ORDER BY 1;
ROLLBACK;
