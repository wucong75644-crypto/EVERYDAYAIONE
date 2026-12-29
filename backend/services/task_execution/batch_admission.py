"""One admission transaction for an already reviewed chat image.

Steer admission takes the same identity, conversation and parent locks. An
earlier edit must be visible here, even if the worker has not polled its inbox.
Existing child receipts never authorize a new purchase.
"""
import time

from services.handlers.chat_image_request import (
    ChatImageNotAcceptedError, validate_single_image_request,
)
from services.websocket_manager import active_task_identity
from .image_resources import fingerprint


def needs_review(owner, call_id):
    operations = getattr(owner, '_task_image_operations', None)
    if call_id in (getattr(operations, 'batch_approval', None) or {}):
        return True
    runtime = getattr(operations, 'runtime', None)
    ledger = getattr(runtime, 'checkpoint_base', {}).get('_media_decisions_v1', {})
    binding = ledger.get('bindings', {}).get(call_id, {})
    if binding.get('tool') == 'generate_image' and binding.get('requires_review', True):
        return True
    # A missing operation object cannot turn a waiting draft into a free-form request.
    bound = getattr(owner, '_chat_source_bindings', {}).get(call_id)
    if bound and bound[1].get('reference') and getattr(owner, '_task_execution_state', None):
        from .item_confirmation import requires_review
        return requires_review(owner._task_execution_state, 'generate_image', bound[1]['reference'])
    return False


def _reject():
    raise ChatImageNotAcceptedError('CHAT_IMAGE_BATCH_CHANGED', '生图确认已失效，请重新核对选稿和费用。')


def _check_quote(proof, snapshot, normalized):
    if not proof or not callable(proof.get('guard')):
        _reject()
    try:
        proof['guard']()
        settings = validate_single_image_request(normalized, len(snapshot['references']))
    except (ValueError, PermissionError):
        _reject()
    if (settings != proof.get('settings')
            or any(snapshot.get(k) != value for k, value in settings.items())
            or fingerprint(snapshot['references']) != proof.get('references')
            or not time.monotonic() < proof['expires']):
        _reject()


def _check_remaining_budget(cur, owner, approvals, parent, limits):
    # Admission counts every accepted request. Wallet credits are debited later,
    # when the worker claims a queued child. Reserve room for both populations.
    cur.execute("""SELECT u.credits,
            COALESCE(array_agg(t.request_params#>>'{_media_request_v1,origin,tool_call_id}')
                     FILTER (WHERE t.id IS NOT NULL), ARRAY[]::text[]) AS accepted,
            COALESCE(sum((t.request_params#>>'{_media_request_v1,estimated_credits}')::int)
                     FILTER (WHERE t.status='pending'
                         AND t.request_params#>>'{_media_lifecycle_v1,phase}'='queued'), 0) AS queued
        FROM users u LEFT JOIN tasks t ON t.user_id=u.id AND t.type='image'
            AND t.org_id IS NOT DISTINCT FROM %s::uuid AND t.conversation_id=%s
            AND t.request_params#>>'{_media_request_v1,origin,parent_task_id}'=%s
        WHERE u.id=%s AND u.status='active' GROUP BY u.id, u.credits""",
        (owner.org_id, owner.conversation_id, str(owner.task_id), owner.user_id))
    wallet = cur.fetchone()
    if not wallet:
        _reject()
    remaining = approvals.keys() - set(wallet['accepted'])
    cost = sum(approvals[key]['settings']['estimated_credits'] for key in remaining)
    budgets = [parent.get(name) or {} for name in ('budget', 'retry')]
    # max_requests limits a single batch. The queue owns active capacity.
    # Historical requests count toward credits only.
    credit_cap = min(b.get('max_credits', limits['max_credits']) for b in [limits, *budgets])
    if (len(approvals) > limits['max_requests']
            or sum(b.get('reserved_credits', 0) for b in budgets) + cost > credit_cap
            or wallet['queued'] + cost > wallet['credits']):
        raise ChatImageNotAcceptedError('CHAT_IMAGE_BUDGET_EXCEEDED', '剩余张数或积分不足，请调整本批选择。')


def accept_reviewed(scoped, owner, snapshot, normalized):
    origin = snapshot['origin']
    call_id = origin['tool_call_id']
    operations = getattr(owner, '_task_image_operations', None)
    runtime = getattr(operations, 'runtime', None)
    approval = (getattr(operations, 'batch_approval', None) or {}).get(call_id)
    with scoped.transaction() as tx:
        if not active_task_identity(tx, owner.user_id, owner.org_id):
            _reject()
        cur = tx._cursor
        # Serialize admissions while allowing the FK KEY SHARE lock needed by
        # parallel tool registration that already holds the parent task lock.
        cur.execute("""SELECT id FROM conversations WHERE id=%s AND user_id=%s
            AND org_id IS NOT DISTINCT FROM %s::uuid AND scope_type='user' FOR NO KEY UPDATE""",
                    (owner.conversation_id, owner.user_id, owner.org_id))
        if not cur.fetchone():
            _reject()
        cur.execute("""SELECT id, request_params->'_media_budget_v1' AS budget,
                      request_params->'_media_retry_budget_v1' AS retry
            FROM tasks WHERE id=%s AND user_id=%s AND type='chat'
            AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s
            AND turn_id=%s AND execution_token=%s FOR UPDATE""",
                    (owner.task_id, owner.user_id, owner.org_id, owner.conversation_id,
                     origin['turn_id'], owner.image_execution_token))
        parent = cur.fetchone()
        if not parent:
            _reject()
        cur.execute("""SELECT id, assistant_message_id, request_params->'_media_request_v1' AS snapshot,
                       request_params->'_media_lifecycle_v1'->>'phase' AS phase FROM tasks
            WHERE type='image' AND user_id=%s AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s
              AND request_params->'_media_request_v1'->'origin'->>'parent_task_id'=%s
              AND request_params->'_media_request_v1'->'origin'->>'tool_call_id'=%s LIMIT 1""",
                    (owner.user_id, owner.org_id, owner.conversation_id, str(owner.task_id), call_id))
        prior = cur.fetchone()
        if prior:
            if prior['snapshot'] != snapshot:
                _reject()
            return dict(outcome='replay', task_id=str(prior['id']),
                        message_id=str(prior['assistant_message_id']), submission_state=prior['phase'])
        if not runtime or str(runtime.task_id) != str(owner.task_id) or 'plan_source' in origin:
            _reject()
        delivered = [str(item.event_id) for item in getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
                     if item.delivered and str(item.owner_task_id) == str(owner.task_id)]
        cur.execute("""SELECT 1 FROM conversation_control_events WHERE task_id=%s AND
            ((event_type IN ('cancel', 'pause', 'steer') AND status='pending')
             OR (event_type='steer' AND status='applied' AND NOT (id=ANY(%s::uuid[]))))
            LIMIT 1""", (owner.task_id, delivered))
        if cur.fetchone() or (owner.cancellation_event is not None and owner.cancellation_event.is_set()):
            _reject()
        if not approval:
            _reject()
        _check_remaining_budget(cur, owner, operations.batch_approval, parent, snapshot['budget'])
        _check_quote(approval, snapshot, normalized)
        grant = getattr(operations, 'chat_grant', None)
        if grant is not None:
            from .chat_grant import claim
            try:
                claim(cur, owner, grant)
            except ValueError:
                _reject()
        # Failures from the RPC or commit are deliberately left to normal
        # uncertain-outcome reconciliation, never converted into a retry.
        return tx.rpc('accept_chat_image_request', {
            'p_parent_task_id': owner.task_id, 'p_execution_token': owner.image_execution_token,
            'p_snapshot': snapshot, 'p_org_id': owner.org_id,
        }).execute().data
