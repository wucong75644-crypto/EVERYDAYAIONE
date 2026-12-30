"""Owner-only projection of persisted scheduled result receipts, never transport secrets."""


def _unique_keys(value):
    return (isinstance(value, list) and all(isinstance(k, str) and k.strip() for k in value)
            and len(value) == len(set(value)))


def _project(row):
    target = row["target_context"]
    channel = target.get("type")
    state = "pending" if row["status"] == "pending" and not row["attempt_count"] else "unknown"
    if channel == "web":
        return {"channel": channel, "state": "saved" if row["saved"] else state}
    if channel not in ("wecom_group", "wecom_user") or not target.get("chatid"):
        return {"channel": "unknown", "state": "unknown"}
    evidence = row["evidence"]
    if not evidence:
        return {"channel": channel, "state": state}
    unknown = {"channel": channel, "state": "unknown"}
    if not isinstance(evidence, dict):
        return unknown

    from services.wecom.delivery_evidence import scheduled_version
    items = evidence.get("items")
    accepted = evidence.get("accepted")
    current = evidence.get("item_key")
    state = evidence.get("state")
    # The recorded manifest, not today's sender implementation, owns the original
    # item boundaries. Validate both the source and destination before counting.
    if (evidence.get("target") != target
            or evidence.get("source_version") != scheduled_version(str(row["run_id"]), "result", row["payload"])
            or state not in ("reserved", "accepted", "retryable", "rejected", "unknown")
            or not items or not _unique_keys(items) or not _unique_keys(accepted)
            or not set(accepted).issubset(items) or current not in items
            or (current in accepted) != (state == "accepted")):
        return unknown
    if state == "accepted" and len(accepted) != len(items):
        state = "partial"
    elif state == "retryable" and row["status"] == "dead":
        state = "stopped"
    return {"channel": channel, "state": state, "accepted_count": len(accepted), "item_count": len(items)}


def project_run_deliveries(db, runs, task, user_id, org_id):
    """Check all runs in one snapshot. A run pointer alone proves neither target nor content."""
    by_id = {str(run["id"]): run for run in runs}
    pointers = {key: run.pop("result_message_id", None) for key, run in by_id.items()}
    if not runs or str(task["user_id"]) != user_id:
        return
    # The JSON projection also reads pre-402 databases, where no evidence column exists.
    with db.pool.connection() as conn:
        rows = conn.execute("""
            SELECT d.id,d.run_id,d.target_context,d.status,d.attempt_count,
                   to_jsonb(d)->'delivery_evidence' AS evidence,
                   CASE WHEN d.target_context->>'type' <> 'web' THEN d.payload END AS payload,
                   c.id IS NOT NULL AS saved
              FROM scheduled_task_deliveries d
              JOIN scheduled_tasks t ON t.id=d.task_id AND t.org_id=d.org_id AND t.user_id=%s
              JOIN scheduled_task_runs r ON r.id=d.run_id AND r.task_id=t.id AND r.org_id=t.org_id
              LEFT JOIN messages m ON d.target_context->>'type'='web' AND m.id=d.id AND m.org_id=d.org_id
                AND m.role='assistant' AND m.status='completed'
                AND jsonb_typeof(d.payload->'content')='array' AND d.payload->'content'<>'[]'::jsonb
                AND m.content::jsonb=d.payload->'content'
              LEFT JOIN conversations c ON c.id=m.conversation_id AND c.org_id=d.org_id AND c.scope_type='user'
                AND c.id::text=d.target_context->>'conversation_id'
                AND c.user_id::text=d.target_context->>'user_id'
             WHERE d.org_id=%s AND d.task_id=%s AND d.delivery_kind='result'
               AND d.run_id=ANY(%s::uuid[])
             ORDER BY d.run_id,d.id
        """, (user_id, org_id, task["id"], list(by_id))).fetchall()
    for row in rows:
        key = str(row["run_id"])
        run = by_id[key]
        run.setdefault("deliveries", []).append(_project(row))
        if (row["saved"] and row["target_context"].get("user_id") == user_id
                and str(row["id"]) == pointers[key]):
            run["result_message_id"] = pointers[key]
