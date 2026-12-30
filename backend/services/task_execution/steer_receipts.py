"""Project original Actor events; never turn a receipt into a new request."""

from core.db_scope import DatabaseAccessKind, database_scope_from_client
from core.exceptions import NotFoundError
from .user_changes import restore
from .user_control import scope_database

# Check current access in the same transaction as every read or withdrawal.
_SCOPE = """
    FROM conversation_control_events e
    JOIN tasks t ON t.id=e.task_id AND t.conversation_id=e.conversation_id
    JOIN conversations c ON c.id=t.conversation_id AND c.user_id=t.user_id
    JOIN users u ON u.id=t.user_id AND u.status='active'
    LEFT JOIN conversation_turn_checkpoints cp ON cp.task_id=t.id
    WHERE e.conversation_id=%(conversation)s AND (e.event_type='steer' OR
           (%(event)s::uuid IS NULL AND %(key)s::text IS NOT NULL AND e.status='applied'
            AND e.event_type IN ('pause','resume','cancel') AND e.payload ? 'message_sha256'))
      AND e.turn_id IS NOT DISTINCT FROM t.turn_id
      AND e.dedupe_key LIKE 'steer:%%'
      AND (%(key)s::text IS NULL OR e.dedupe_key=%(key)s)
      AND (%(event)s::uuid IS NULL OR e.id=%(event)s)
      AND t.type='chat' AND t.delivery_context @> '{"actor":true}'::jsonb
      AND c.scope_type='user' AND t.user_id=%(user)s
      AND t.org_id IS NOT DISTINCT FROM %(org)s::uuid
      AND c.org_id IS NOT DISTINCT FROM t.org_id
      AND (t.org_id IS NULL OR EXISTS (
        SELECT 1 FROM org_members m JOIN organizations o ON o.id=m.org_id
        WHERE m.org_id=t.org_id AND m.user_id=t.user_id AND m.status='active' AND o.status='active'))
"""
_FIELDS = """
    SELECT t.id AS owner, t.status AS task_status, t.conversation_id,
        COALESCE(NULLIF(t.client_task_id,''),NULLIF(t.external_task_id,''),t.id::text) AS task_id,
        t.delivery_context->>'logical_task_id' AS logical_id,
        e.id AS event_id,e.dedupe_key,e.status,e.payload->>'message' AS message,
        e.event_type,e.payload->>'message_sha256' AS fingerprint,
        e.applied_at IS NOT NULL AND e.applied_execution_token IS NULL AS user_ignored,
        cp.state->'_task_user_changes' AS changes, cp.state->'_task_direct_seen' AS seen,
        cp.state#>>'{_request_context_v1,catalog_version}' AS catalog_version,
        COALESCE(cp.state#>>'{_task_execution,root_task_id}',
                 cp.state#>>'{_task_bootstrap,input,task_id}') AS root,
        (COALESCE((cp.state#>>'{_task_execution,image_binding_version}')::int,0)>=3
         OR cp.state#>>'{_task_bootstrap,input,model_directed}'='true'
         OR cp.state#>>'{_task_bootstrap,input,require_coverage_review}'='true') IS TRUE AS managed
"""


def _project(row):
    event = str(row['event_id'])
    owner = str(row['owner'])
    if row['event_type'] != 'steer':
        return dict(conversation_id=str(row['conversation_id']), task_id=row['task_id'],
                    request_id=row['dedupe_key'][6:], event_id=event, status='control_accepted',
                    can_withdraw=False, message='', message_sha256=row['fingerprint'])
    terminal = row['task_status'] in {'failed', 'cancelled', 'completed'}
    status, withdrawable = 'enqueued', False
    if row['status'] == 'ignored':
        status = 'withdrawn' if row['user_ignored'] else 'unprocessed'
    elif row['managed'] and row['root']:
        # An applied event may only have been copied to the durable inbox.
        # Only a completed model iteration advances the direct-mode cursor.
        seen = row['seen'] or []
        try:
            payload = {'_task_user_changes': row['changes'], '_task_direct_seen': seen,
                       '_request_context_v1': {'catalog_version': 2 if row['catalog_version'] == '2' else 1}}
            changes = restore(payload, root_task_id=row['root'], owner_task_id=owner,
                              inherited_root_task_id=row['logical_id'])
        except ValueError:
            pass  # Neither infer consumption nor allow withdrawal from conflicting evidence.
        else:
            item = next((i for i in changes.items if str(i.event_id) == event), None) if changes else None
            if item is None:
                withdrawable = not terminal and row['status'] == 'pending'
                if terminal:
                    status = 'unprocessed'
            elif (row['status'] == 'applied' and str(item.owner_task_id) == owner
                  and item.message == row['message']):
                if item.delivered:
                    status = 'delivered'
                    if row['catalog_version'] == '2' and event in seen:
                        status = 'processed'
                    elif row['catalog_version'] == '2' and terminal:
                        status = 'unprocessed'
                elif terminal:
                    status = 'unprocessed'
    elif terminal and row['status'] == 'pending':
        status = 'unprocessed'
    return dict(conversation_id=str(row['conversation_id']), task_id=row['task_id'],
                request_id=row['dedupe_key'][6:], event_id=event, status=status,
                can_withdraw=withdrawable, message=row['message'])


def receipts(db, *, user_id, org_id, conversation_id, request_id=None, withdraw=None):
    current = database_scope_from_client(db)
    if current and (current.actor_user_id != user_id or current.org_id != org_id
                    or current.access_kind != DatabaseAccessKind.RUNTIME):
        raise NotFoundError('找不到可核对的追加消息')
    database = scope_database(db, user_id, org_id)
    args = dict(user=user_id, org=org_id, conversation=conversation_id,
                key=f'steer:{request_id}' if request_id else None, event=withdraw.event_id if withdraw else None)
    with database.transaction() as tx:
        cursor = tx._cursor
        if not withdraw:
            cursor.execute(_FIELDS + _SCOPE + """
                ORDER BY (e.status='pending' AND t.status IN ('running','paused','pending')) DESC,
                         e.event_sequence DESC LIMIT 50""", args)
            return {'items': [_project(row) for row in cursor.fetchall()]}

        # Same lock order as capture_agent_task_user_change. Re-read after
        # locking: capture may have won while this transaction was waiting.
        cursor.execute('SELECT t.id ' + _SCOPE + ' FOR UPDATE OF t', args)
        task = cursor.fetchone()
        if not task:
            raise NotFoundError('找不到可核对的追加消息')
        cursor.execute('SELECT task_id FROM conversation_turn_checkpoints WHERE task_id=%s FOR UPDATE',
                       (task['id'],))
        cursor.execute(_FIELDS + _SCOPE + ' FOR UPDATE OF e', args)
        row = cursor.fetchone()
        if not row or row['task_id'] != withdraw.task_id or row['owner'] != task['id']:
            raise NotFoundError('找不到可核对的追加消息')
        result = _project(row)
        if result['can_withdraw']:
            cursor.execute("""UPDATE conversation_control_events SET status='ignored', applied_at=now()
                WHERE id=%s AND task_id=%s AND status='pending' AND applied_execution_token IS NULL
                RETURNING id""", (row['event_id'], row['owner']))
            if cursor.fetchone():
                return {**result, 'status': 'withdrawn', 'can_withdraw': False}
        return {**result, 'can_withdraw': False}
