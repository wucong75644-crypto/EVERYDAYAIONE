"""Serialize a single replacement order on the existing chat image child.

The supplier request is always outside the transaction. A committed sending
marker is terminal for dispatch, including loss of the commit acknowledgement.
"""
import asyncio
from datetime import datetime

from psycopg.types.json import Jsonb

from core.task_config import IMAGE_TASK_TIMEOUT_MINUTES
from services.handlers.chat_image_request import (
    LIFECYCLE_KEY, REQUEST_KEY, validate_single_image_request, verify_frozen_request,
)
from services.handlers.media_dispatch import valid_new_order
from services.kie_mcp_recovery import failure_details


def _owned_credit(cur, row, snapshot):
    # Match 274 publication's user -> credit lock order. The original lock
    # must still cover this exact child. Do not debit or extend any ledger.
    fields = {k: snapshot[k] for k in ('mode', 'prompt', 'model', 'aspect_ratio', 'resolution',
                                        'output_format', 'background') if k in snapshot}
    try:
        current = validate_single_image_request(fields, len(snapshot['references']))
    except ValueError:
        return False
    if any(current[k] != snapshot.get(k) for k in ('model', 'estimated_credits',
                                                    'estimated_provider_credits', 'num_images')):
        return False
    user, org = row['user_id'], row['org_id']
    cur.execute("SELECT 1 FROM public.users WHERE id=%s AND status::text='active' FOR SHARE", (user,))
    if not cur.fetchone():
        return False
    cur.execute("""SELECT 1 FROM public.credit_transactions
                   WHERE id=%s AND task_id=%s AND user_id=%s AND org_id IS NOT DISTINCT FROM %s::uuid
                     AND type='lock' AND status='pending' AND expires_at IS NULL AND amount=%s AND amount=%s
                   FOR UPDATE""", (row['credit_transaction_id'], row['id'], user, org,
                                   row['credits_locked'], snapshot['estimated_credits']))
    return bool(cur.fetchone())


def _eligible(row, snapshot, payload):
    origin = snapshot.get('origin') or {}
    try:
        verify_frozen_request(snapshot)
    except ValueError:
        return False
    return (payload.get('status') == 'failed' and str(payload.get('fail_code')) == '400'
            and not payload.get('image_urls') and not payload.get('cancelled')
            and failure_details(dict(failCode='400', failMsg=payload.get('error')))['category'] == 'image_fetch_failure'
            and snapshot['mode'] == 'image_to_image' and bool(snapshot['references'])
            and snapshot['model'] == row['model_id'] and snapshot['num_images'] == 1
            and not origin.get('destination') and bool(origin.get('parent_task_id'))
            and origin.get('context_scope') == 'user'
            and str(row['user_id']) == origin.get('actor_user_id') == origin.get('workspace_owner_id')
            and str(row['conversation_id']) == origin.get('conversation_id')
            and str(row['org_id']) == str(origin.get('org_id')))


def _record(cur, row, payload):
    cur.execute("SELECT public.record_chat_image_provider_result(%s,%s,%s) AS r",
                (row['id'], Jsonb(payload), row['org_id']))
    return cur.fetchone()['r']['outcome']


def _store(cur, row, state, external, *, dispatch=False):
    # Check organization membership at the actual dispatch marker using
    # the same SELECT-only rights as initial authorization (migration 273).
    cur.execute("""UPDATE public.tasks t SET external_task_id=%s,
                   request_params=jsonb_set(request_params, '{_media_lifecycle_v1}', %s),
                   version=coalesce(version,0)+1 WHERE t.id=%s
                     AND (NOT %s OR t.org_id IS NULL OR EXISTS(
                        SELECT 1 FROM public.org_members m JOIN public.organizations o ON m.org_id=o.id
                        WHERE m.org_id=t.org_id AND m.user_id=t.user_id
                          AND m.status='active' AND o.status='active'))
                   RETURNING t.id""", (external, Jsonb(state), row['id'], dispatch))
    if cur.fetchone():
        return True
    if dispatch:
        return False
    raise RuntimeError('CHAT_FETCH_UPDATE_LOST')


def _now(cur):
    cur.execute('SELECT clock_timestamp() AS t')
    return cur.fetchone()['t']


def _advance(cur, task, action, kw):
    org = task.get('org_id')
    cur.execute('SELECT public.assert_chat_image_worker(%s::uuid)', (org,))
    params = task['request_params']
    gate = 'ready'
    if action in ('send', 'restage') and params.get('_agent_task_dependency_v1'):
        # 365 locks conversation and logical owner before locking the child.
        cur.execute('SELECT public.agent_child_revision_gate(%s,%s) AS gate', (task['id'], org))
        gate = cur.fetchone()['gate']
    cur.execute("""SELECT * FROM public.tasks WHERE id=%s AND type='image'
                   AND org_id IS NOT DISTINCT FROM %s::uuid AND user_id=%s AND status='running'
                   AND external_task_id=%s FOR UPDATE""",
                (task['id'], org, task['user_id'], task.get('external_task_id')))
    row = cur.fetchone()
    if not row:
        return 'ignored'
    live = row['request_params']
    state = live.get(LIFECYCLE_KEY, {})
    snapshot = live.get(REQUEST_KEY)
    expected = params.get(LIFECYCLE_KEY, {})
    if (not snapshot or state.get('phase') not in ('accepted', 'uncertain')
            or not state.get('claim_token') or state['claim_token'] != expected.get('claim_token')
            or snapshot != params.get(REQUEST_KEY)
            or live.get('_agent_task_dependency_v1') != params.get('_agent_task_dependency_v1')):
        return 'ignored'
    external = row['external_task_id']
    fetch = state.get('chat_fetch', {})
    phase = fetch.get('phase')
    if fetch and (fetch.get('request_hash') != snapshot.get('request_hash')
                  or phase not in ('waiting', 'sending', 'submitted')
                  or external != fetch.get('replacement' if phase == 'submitted' else 'original')):
        return 'ignored'
    if action == 'result':
        if phase == 'sending' or phase == 'waiting' and kw['payload'].get('status') != 'success':
            return 'ignored'
        return _record(cur, row, kw['payload'])
    if action in ('unknown', 'timeout', 'conflict'):
        if action == 'conflict' and phase == 'sending':
            return 'ignored'  # Original receipt cannot settle the in-flight replacement.
        if (phase == 'waiting' and action != 'conflict') or (action == 'unknown' and phase != 'sending'):
            return 'ignored'
        if action == 'timeout' and phase == 'sending' and _now(cur).timestamp() < fetch['send_deadline']:
            return 'ignored'
        cur.execute('SELECT public.mark_chat_image_uncertain(%s,%s,%s,%s) AS r',
                    (row['id'], state['claim_token'], kw['seconds'], org))
        return cur.fetchone()['r']['outcome']
    if state['phase'] != 'accepted':
        return 'ignored'
    if action == 'wait':
        if phase == 'waiting':
            return 'waiting'
        if phase:
            return 'ignored'
        if not _eligible(row, snapshot, kw['payload']):
            return _record(cur, row, kw['payload'])
        accepted = datetime.fromisoformat(state['accepted_at']).timestamp()
        deadline = accepted + kw['window']
        now = _now(cur).timestamp()
        # A poll can observe a failed order after the upload cutoff. Keep a
        # bounded dispatch grace only for cache entries ready before cutoff.
        dispatch_deadline = min(max(deadline, now + 60), accepted + IMAGE_TASK_TIMEOUT_MINUTES * 60)
        if dispatch_deadline <= now:
            return _record(cur, row, kw['payload'])
        state['chat_fetch'] = dict(phase='waiting', original=external, deadline=deadline,
                                   dispatch_deadline=dispatch_deadline,
                                   payload=kw['payload'], request_hash=snapshot['request_hash'])
        _store(cur, row, state, external)
        return 'waiting'
    if action == 'reject' and phase == 'sending':
        return _record(cur, row, fetch['payload'])
    if phase == 'waiting' and action in ('fail', 'send', 'restage'):
        # A worker looking at an earlier upload key cannot settle the new attempt.
        if row['version'] != task.get('version') or expected.get('chat_fetch') != fetch:
            return 'ignored'
        if action == 'fail':
            return _record(cur, row, fetch['payload'])
        if action == 'restage' and fetch.get('restaged'):
            return 'ignored'
        if gate in ('pending', 'paused') and _now(cur).timestamp() < fetch['dispatch_deadline']:
            return 'ignored'
        if (gate != 'ready' or not _eligible(row, snapshot, fetch['payload'])
                or not _owned_credit(cur, row, snapshot)):
            return _record(cur, row, fetch['payload'])
        now = _now(cur).timestamp()
        if now >= fetch['dispatch_deadline']:
            return _record(cur, row, fetch['payload'])
        if action == 'restage':
            if fetch['deadline'] - now < 12:
                return 'ignored'
            fetch.update(restaged=True, restaged_at=now)
        else:
            fetch.update(phase='sending', send_deadline=now + kw.get('seconds', 60))
        if not _store(cur, row, state, external, dispatch=True):
            return _record(cur, row, fetch['payload'])
        return 'restaging' if action == 'restage' else 'sending'
    if action == 'bind' and phase == 'sending':
        order = kw['new_id']
        if not valid_new_order(row, order, live) or len(order) > 100 or order == external:
            return 'ignored'
        # Global uniqueness also enforced across RLS scopes by migration 252.
        cur.execute('SELECT 1 FROM public.tasks WHERE external_task_id=%s', (order,))
        if cur.fetchone():
            return 'ignored'
        fetch.update(phase='submitted', replacement=order)
        state['accepted_at'] = _now(cur).isoformat()
        _store(cur, row, state, order)
        return 'submitted'
    return 'ignored'


async def transition(lifecycle, task, action, **kw):
    def run():
        with lifecycle.scoped(task).transaction() as tx:
            return _advance(tx._cursor, task, action, kw)
    return await asyncio.to_thread(run)
