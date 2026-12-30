"""Compact host observations for closed turns. Never interpret tool prose as a receipt."""

from __future__ import annotations

import json
from collections import Counter

_MAX_DIGEST_BYTES = 800
_MAX_TOOL_ENTRIES = 8
STATE_LABELS = {
    'returned': '调用已返回',
    'miss': '本次查找未匹配',
    'error': '调用失败',
    'cancelled': '已取消',
    'not_dispatched': '未派发',
    'accepted': '已受理',
    'partial': '部分完成',
    'confirmation_required': '待确认',
    'unknown': '状态未知',
    'empty': '查询为空',
    'timeout': '执行超时',
    'plan': '仅提供计划',
    'waiting': '等待处理',
}


def step_state(block: dict) -> str:
    execution = block.get('execution_status')
    if execution == 'not_started':
        return 'not_dispatched'
    if execution == 'uncertain':
        return 'unknown'
    if execution in ('accepted', 'partial', 'confirmation_required', 'cancelled'):
        return execution
    facts = block.get('business_facts')
    if facts is not None and not isinstance(facts, dict):
        return 'unknown'
    business = (facts or {}).get('business_status')
    if business in ('empty', 'partial', 'timeout', 'plan', 'waiting', 'unknown', 'error', 'cancelled'):
        return business
    return {'completed': 'returned', 'error': 'error', 'cancelled': 'cancelled'}.get(
        block.get('status'), 'unknown')


def receipt_state(result) -> str:
    """Keep the execution boundary distinct from the business outcome."""
    facts = result.business_facts()
    if facts.get('submission_state') == 'confirmation_required' or result.status == 'confirmation_required':
        return 'confirmation_required'
    if result.execution.cancelled:
        return 'cancelled'
    metadata = result.metadata
    if not isinstance(metadata, dict):
        return 'unknown'
    outcome = result.outcome
    if outcome == 'uncertain' or facts.get('submission_state') in ('uncertain', 'acceptance_unknown', 'outcome_unknown'):
        return 'unknown'
    if outcome in ('not_started', 'not_dispatched'):
        return 'not_dispatched'
    if facts['business_status'] == 'partial':
        return 'partial'
    if result.is_failure:
        return 'error'
    if facts.get('submission_state') == 'accepted' and facts['business_status'] == 'waiting':
        return 'accepted'
    return 'returned'


def execution_status(result) -> str | None:
    """The same refinement goes to live and persisted tool steps."""
    receipt = receipt_state(result)
    if receipt == 'unknown':
        return 'uncertain'
    if receipt == 'not_dispatched':
        return 'not_started'
    return None if receipt in ('returned', 'error') else receipt


def record_hidden_receipt(prepared, call, state):
    """Host-owned results with no tool step can only appear in the digest."""
    context = getattr(prepared, 'tool_context', None)
    if not hasattr(prepared, 'messages'):
        # Legacy isolated hosts have no live proposal object. Only unique IDs may match.
        receipts = getattr(context, 'digest_receipts', None)
        if isinstance(receipts, dict):
            key = (call['name'], call['id'])
            receipts[key] = 'unknown' if key in receipts else state
        return
    record_attempt(prepared.messages, context, call, state)


def record_attempt(messages, tool_context, call, state):
    """Bind to the actual assistant proposal. No persisted identifier is an attempt proof."""
    receipts = getattr(tool_context, 'digest_receipts', None)
    if not isinstance(receipts, dict):
        return
    for message in reversed(messages):
        if message.get('role') != 'assistant':
            continue
        candidates = [item for item in message.get('tool_calls') or ()
                      if isinstance(item, dict) and item.get('id') == call['id']
                      and isinstance(item.get('function'), dict) and item['function'].get('name') == call['name']]
        if candidates:
            if len(candidates) == 1:
                item = candidates[0]
                receipts[id(item)] = item, ('unknown' if id(item) in receipts else state)
            return


def observed_state(step: str | None, receipt: str | None) -> str:
    # A generic completed step records a return, not business success.
    if receipt is None:
        return step or 'unknown'
    if step in (None, 'returned', receipt):
        return receipt
    if step == 'error' and receipt in ('not_dispatched', 'confirmation_required'):
        return receipt
    if step == 'not_dispatched' and receipt == 'confirmation_required':
        return receipt
    return 'unknown'


def build_tool_digest(messages, conversation_id, *, blocks=(), receipts=None):
    """One entry per proposal. Reused transport IDs alone cannot identify an attempt."""
    calls = [(fn.get('name'), call.get('id'), call)
             for msg in messages if msg.get('role') == 'assistant'
             for call in msg.get('tool_calls') or () if isinstance(call, dict)
             if isinstance(fn := call.get('function'), dict) and isinstance(fn.get('name'), str)]
    if not calls:
        return None
    counts = Counter((name, key) for name, key, _ in calls if isinstance(key, str))
    steps = {}
    for block in blocks:
        if block.get('type') == 'tool_step':
            key = block.get('tool_name'), block.get('tool_call_id')
            steps[key] = step_state(block) if key not in steps else 'unknown'

    entries = []
    digest = {'version': 2, 'tools': entries}
    for name, call_id, proposal in calls[:_MAX_TOOL_ENTRIES]:
        entry = {'name': name, 'state': 'unknown'}
        key = name, call_id
        if isinstance(call_id, str) and call_id:
            entry['call_id'] = call_id
        bound = (receipts or {}).get(id(proposal))
        receipt = bound[1] if bound and bound[0] is proposal else None
        if 'call_id' in entry and counts[key] == 1:
            entry['state'] = observed_state(steps.get(key), receipt or (receipts or {}).get(key))
        elif receipt:
            entry['state'] = receipt
        entries.append(entry)
        if len(json.dumps(digest, ensure_ascii=False).encode()) > _MAX_DIGEST_BYTES:
            entries.pop()
            break
    if len(entries) < len(calls):
        digest['truncated'] = True
        while entries and len(json.dumps(digest, ensure_ascii=False).encode()) > _MAX_DIGEST_BYTES:
            entries.pop()
    return digest


def format_tool_digest(digest: dict | None) -> str:
    if not isinstance(digest, dict) or not isinstance(digest.get('tools'), list):
        return ''
    lines = []
    for entry in digest['tools']:
        if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
            continue
        name = entry['name']
        if digest.get('version') == 2:
            state = entry.get('state')
            label = STATE_LABELS.get(state, STATE_LABELS['unknown']) if isinstance(state, str) else STATE_LABELS['unknown']
            call = entry.get('call_id')
            suffix = f' (call_id={json.dumps(call, ensure_ascii=False)})' if isinstance(call, str) and call else ''
            lines.append(f'- {label} {name}{suffix}')
        else:
            # Legacy ok came from keyword matching. It cannot attest to a return.
            hint = _safe_history_hint(entry)
            lines.append(f'- 旧摘要，状态未知 {name}' + (f': {hint}' if hint else ''))
    if digest.get('truncated') is True:
        lines.append('- 工具摘要已截断')
    return '\n\n[上轮工具执行记录]\n' + '\n'.join(lines) if lines else ''


def _safe_history_hint(entry: dict) -> str:
    hint = entry.get('hint')
    if (entry.get('name') == 'code_execute' or not isinstance(hint, str)
            or 'staging/' in hint or 'STAGING_DIR' in hint):
        return ''
    return hint[:50]
