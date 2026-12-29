"""Resolve the original source and recipient together before each WeCom reservation."""

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


async def _authorized_row(db, query, params):
    async with db.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, params)
        rows = await cursor.fetchmany(2)
    if len(rows) != 1:
        raise PermissionError
    return rows[0]


async def conversation_scope(db, claim, task, message):
    target = claim.target_context
    web = claim.delivery_kind == "web_user_message"
    context = task.get("delivery_context") or {}
    if (not target.get("org_id") or not target.get("corp_id") or not target.get("chatid")
            or target.get("channel") != "wecom" or target.get("actor") is not True
            or target.get("transport") not in ("smart_robot", "app")
            or context.get("actor") is not True
            or (web and (context.get("channel") != "web" or target.get("stream_id")))
            or (not web and (context != target or task["status"] not in ("failed", "completed")))):
        raise PermissionError
    if message is not None and (
        message.get("id") != task.get("input_message_id" if web else "assistant_message_id")
        or message.get("message_kind") != "conversation"
        or (not web and message.get("reply_to_message_id") != task.get("input_message_id"))
        or message.get("conversation_id") != task["conversation_id"]
        or message.get("org_id") != task["org_id"]
        or message.get("role") != ("user" if web else "assistant")
        or message.get("status") != "completed"
        or message.get("turn_id") != task.get("turn_id")
        or (web and message.get("sender_user_id") not in (None, task["user_id"]))
    ):
        raise PermissionError
    source = message or {}
    await _authorized_row(db, """
        SELECT d.id
        FROM conversation_deliveries d
        JOIN tasks t ON t.id=d.task_id AND t.type='chat'
        JOIN users u ON u.id=t.user_id AND u.status='active'
        JOIN organizations o ON o.id=t.org_id AND o.status='active'
        JOIN org_members a ON a.org_id=o.id AND a.user_id=u.id AND a.status='active'
        JOIN conversations c ON c.org_id=o.id AND c.id=t.conversation_id AND c.source='wecom'
        JOIN conversation_channel_bindings b ON b.conversation_id=c.id AND b.org_id=o.id
            AND b.channel=d.channel AND b.corp_id=d.target_context->>'corp_id'
            AND b.external_chat_id=d.target_context->>'chatid' AND c.scope_id=b.external_chat_id
            AND b.chat_type=d.target_context->>'chattype'
        WHERE d.id=%s AND d.channel='wecom' AND d.delivery_kind=%s AND d.target_context=%s
          AND t.id=%s AND t.org_id=%s AND t.user_id=%s AND t.conversation_id=%s
          AND t.delivery_context=%s AND t.turn_id IS NOT DISTINCT FROM %s
          AND ((d.delivery_kind='assistant_terminal' AND t.status='failed'
                AND %s::boolean AND t.error_message IS NOT DISTINCT FROM %s)
            OR ((d.delivery_kind='web_user_message' OR t.status='completed')
                AND EXISTS (SELECT FROM messages m WHERE m.id=%s AND m.org_id=t.org_id
                    AND m.conversation_id=c.id AND m.turn_id IS NOT DISTINCT FROM t.turn_id
                    AND m.message_kind='conversation' AND m.status='completed'
                    AND m.content=%s AND m.context_revision IS NOT DISTINCT FROM %s
                    AND ((d.delivery_kind='web_user_message' AND m.id=t.input_message_id
                          AND m.role='user' AND (m.sender_user_id IS NULL OR m.sender_user_id=t.user_id))
                      OR (d.delivery_kind='assistant_terminal' AND m.id=t.assistant_message_id
                          AND m.role='assistant' AND m.reply_to_message_id IS NOT DISTINCT FROM t.input_message_id)))))
          AND o.wecom_corp_id=b.corp_id
          AND ((b.chat_type='group' AND c.scope_type='channel' AND c.user_id IS NULL
                AND b.owner_user_id IS NULL AND d.target_context->>'transport'='smart_robot')
            OR (b.chat_type='single' AND c.scope_type='user' AND c.user_id=u.id
                AND b.owner_user_id=u.id AND EXISTS (
                    SELECT FROM wecom_user_mappings m WHERE m.user_id=u.id AND m.org_id=o.id
                    AND m.corp_id=b.corp_id AND m.wecom_userid=d.target_context->>'wecom_userid')))
    """, (claim.delivery_id, claim.delivery_kind, Jsonb(target), claim.task_id, target["org_id"],
          task["user_id"], task["conversation_id"], Jsonb(context), task.get("turn_id"),
          message is None, task.get("error_message"), source.get("id"),
          Jsonb(source.get("content")), source.get("context_revision")))


_SCHEDULED_TARGET = """
        SELECT t.id::text, t.user_id::text, t.push_target, r.definition_snapshot,
               d.org_id, d.status, d.lease_token, d.lease_expires_at, d.delivery_evidence
        FROM scheduled_task_deliveries d
        JOIN scheduled_task_runs r ON r.id=d.run_id AND r.task_id=d.task_id AND r.org_id=d.org_id
        JOIN scheduled_tasks t ON t.id=r.task_id AND t.org_id=r.org_id
        JOIN users u ON u.id=t.user_id AND u.status='active'
        JOIN organizations o ON o.id=t.org_id AND o.status='active'
        JOIN org_members a ON a.org_id=o.id AND a.user_id=u.id AND a.status='active'
        WHERE d.id=%s AND d.run_id=%s AND d.org_id=%s AND d.delivery_kind=%s
          AND d.target_context=%s AND d.payload=%s
          AND ((d.target_context->>'type'='wecom_group' AND d.delivery_kind='result'
            AND 1=(SELECT count(*) FROM wecom_chat_targets g
              WHERE g.org_id=o.id AND g.chatid=d.target_context->>'chatid'
              AND g.chat_type='group' AND g.is_active AND coalesce(o.wecom_corp_id,'')=g.corp_id))
          OR (d.target_context->>'type'='wecom_user'
            AND 1=(SELECT count(*) FROM wecom_user_mappings m
              JOIN users s ON s.id=m.user_id AND s.status='active'
              JOIN org_members n ON n.org_id=m.org_id AND n.user_id=s.id AND n.status='active'
              WHERE m.org_id=o.id AND m.wecom_userid=d.target_context->>'chatid'
              AND coalesce(o.wecom_corp_id,'')=m.corp_id
              AND (d.delivery_kind='result' OR m.user_id=t.user_id))))
    """


def _scheduled_params(claim):
    return (claim.delivery_id, claim.run_id, claim.org_id, claim.delivery_kind,
            Jsonb(claim.target_context), Jsonb(claim.payload))


async def scheduled_scope(db, claim):
    row = await _authorized_row(db, _SCHEDULED_TARGET, _scheduled_params(claim))
    _check_scheduled_target(row, claim)


async def scheduled_video_scope(db, claim, item, parts):
    """Use one statement snapshot for the lease, recipient and registered output.

    The scalar subquery requires one source per reference, including old
    snapshots without task_id. Never validate several assets in separate snapshots.
    """
    row = await _authorized_row(db, "WITH target AS (" + _SCHEDULED_TARGET + """)
        SELECT t.*, ARRAY(
          SELECT (
            SELECT jsonb_build_object('child_id',child.id,'output',child.request_params->'_agent_video_output_v1')
            FROM user_assets asset
            JOIN user_asset_refs ref ON ref.asset_id=asset.id AND ref.org_id=t.org_id
              AND ref.actor_user_id::text=t.user_id AND ref.source_type='generated'
              AND ref.source_kind='video_task' AND ref.ref_kind='task' AND ref.content_index=0
            JOIN tasks child ON child.id=ref.source_task_id AND child.org_id=t.org_id
              AND child.user_id=ref.actor_user_id AND child.conversation_id=ref.conversation_id
              AND child.assistant_message_id=ref.source_message_id
              AND child.type='video' AND child.status='completed'
              AND child.request_params#>>'{_agent_video_lifecycle_v1,phase}'='published'
              AND child.request_params#>>'{_agent_video_output_v1,asset_id}'=asset.id::text
              AND child.request_params#>>'{_agent_video_output_v1,object_key}'=asset.storage_key
              AND child.request_params#>>'{_agent_video_output_v1,url}'=asset.original_url
              AND child.request_params#>>'{_agent_video_output_v1,content_sha256}'=asset.content_sha256
              AND child.result_data->>'asset_id'=asset.id::text
              AND child.result_data->>'url'=asset.original_url
              AND child.result_data->>'content_sha256'=asset.content_sha256
            WHERE asset.id=(part->>'asset_id')::uuid AND asset.org_id=t.org_id
              AND asset.storage_scope='user' AND asset.storage_owner_key=t.user_id
              AND asset.media_type='video' AND asset.status='ready' AND asset.storage_provider='oss'
              AND asset.original_url=part->>'url' AND asset.download_url=asset.original_url
              AND asset.content_sha256=part->>'content_sha256'
          ) FROM jsonb_array_elements(%s) AS refs(part)
        ) AS videos
        FROM target t
        WHERE t.status='delivering' AND t.lease_token=%s AND t.lease_expires_at>clock_timestamp()
          AND t.delivery_evidence->>'state'='reserved' AND t.delivery_evidence->>'item_key'=%s
    """, (*_scheduled_params(claim), Jsonb(parts), claim.lease_token, item.key))
    _check_scheduled_target(row, claim)
    videos = []
    for part, source in zip(parts, row["videos"], strict=True):
        if not source or part.get("task_id", source["child_id"]) != source["child_id"]:
            raise PermissionError
        task = dict(id=source["child_id"], user_id=row["user_id"], org_id=claim.org_id)
        videos.append((task, source["output"]))
    return videos


def _check_scheduled_target(row, claim):
    from services.scheduler.task_executor import ScheduledTaskExecutor

    target = claim.target_context
    snapshot = row["definition_snapshot"] or {}
    if snapshot and (snapshot.get("user_id") != row["user_id"]
                     or snapshot.get("org_id") != claim.org_id or snapshot.get("id") != row["id"]):
        raise PermissionError
    if claim.delivery_kind == "result":
        for config in (row["push_target"], snapshot.get("push_target", row["push_target"])):
            if not any(t.get("type") == target["type"]
                       and (t.get("chatid") or t.get("wecom_userid")) == target["chatid"]
                       for t in ScheduledTaskExecutor._iter_targets(config)):
                raise PermissionError


def _web_recipient_allowed(row, target):
    """Mirror explicit web targets and the implicit owner copy in the origin chat."""
    from services.scheduler.task_executor import ScheduledTaskExecutor

    snapshot = row["definition_snapshot"]
    if snapshot is not None and any(snapshot.get(k) != row[k] for k in ("id", "user_id", "org_id")):
        return False
    for config in (row, snapshot) if snapshot is not None else (row,):
        if row["user_id"] == target["user_id"] and config.get("origin_conversation_id"):
            if config["origin_conversation_id"] != target["conversation_id"]:
                return False
            continue
        if not any(t.get("type") == "web" and t.get("user_id") == target["user_id"]
                   and t.get("conversation_id", target["conversation_id"]) == target["conversation_id"]
                   for t in ScheduledTaskExecutor._iter_targets(config.get("push_target"))):
            return False
    return True


async def scheduled_web_scope(db, claim, *, save=False):
    """Hold qualification locks through the original RPC, never across network hints."""
    target = claim.target_context
    async with db.pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        # Same delivery -> conversation lock order as save_scheduled_web_delivery.
        await cur.execute("""
            SELECT task_id FROM scheduled_task_deliveries
            WHERE id=%s AND run_id=%s AND org_id=%s AND delivery_kind='result'
              AND target_context=%s AND payload=%s AND status='delivering'
              AND lease_token=%s AND lease_expires_at>clock_timestamp()
            FOR UPDATE
        """, (claim.delivery_id, claim.run_id, claim.org_id, Jsonb(target),
              Jsonb(claim.payload), claim.lease_token))
        delivery = await cur.fetchone()
        if not delivery:
            raise PermissionError
        await cur.execute("""
            SELECT id FROM conversations WHERE id=%s AND org_id=%s
              AND user_id=%s AND scope_type='user' FOR UPDATE
        """, (target["conversation_id"], claim.org_id, target["user_id"]))
        if not await cur.fetchone():
            raise PermissionError
        await cur.execute("""
            SELECT t.id::text, t.user_id::text, t.org_id::text, t.push_target,
                   t.origin_conversation_id::text, r.definition_snapshot
            FROM scheduled_tasks t
            JOIN scheduled_task_runs r ON r.task_id=t.id AND r.org_id=t.org_id
            JOIN organizations o ON o.id=t.org_id AND o.status='active'
            JOIN users u ON u.id=t.user_id AND u.status='active'
            JOIN org_members a ON a.org_id=o.id AND a.user_id=u.id AND a.status='active'
            JOIN users s ON s.id=%s AND s.status='active'
            JOIN org_members n ON n.org_id=o.id AND n.user_id=s.id AND n.status='active'
            WHERE t.id=%s AND r.id=%s AND t.org_id=%s
            FOR SHARE OF t,o,u,a,s,n
        """, (target["user_id"], delivery["task_id"], claim.run_id, claim.org_id))
        row = await cur.fetchone()
        if not row or not _web_recipient_allowed(row, target):
            raise PermissionError
        if save:
            await cur.execute("SELECT public.save_scheduled_web_delivery(%s,%s) AS result",
                              (claim.delivery_id, claim.lease_token))
            return (await cur.fetchone())["result"]
        await cur.execute("""
            SELECT id FROM messages WHERE id=%s AND conversation_id=%s AND org_id=%s
              AND role='assistant' AND status='completed' AND content=%s
        """, (claim.delivery_id, target["conversation_id"], claim.org_id, Jsonb(claim.payload["content"])))
        if not await cur.fetchone():
            raise PermissionError
