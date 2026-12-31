"""Read typed receipts without deriving outcomes from display strings or audit success."""
from __future__ import annotations

import hashlib
import json
from typing import get_args

from schemas.tool_facts import BusinessStatus, SubmissionState
from services.changeset import ChangeSetStatus
from .definitions.media import has_child_reference


_STATES = get_args(BusinessStatus)
_STAGES = get_args(SubmissionState)
_UNCERTAIN = ('uncertain', 'acceptance_unknown', 'outcome_unknown')


def _ref(*items):
    payload = json.dumps(items, ensure_ascii=True, separators=(',', ':')).encode()
    return hashlib.sha256(payload).hexdigest()[:32]


def _coverage(meta, state):
    page = meta.get('pagination')
    page = page if isinstance(page, dict) else {}
    flags = [src.get(key) for src in (meta, page)
             for key in ('has_more', 'has_more_text', 'platform_has_more')]
    more = any(flag is True for flag in flags) or any(
        isinstance(src.get('next_cursor'), str) and bool(src['next_cursor']) for src in (meta, page))
    truncated = meta.get('truncated') is True or page.get('truncated') is True
    facts = {}
    if more or any(flag is False for flag in flags):
        facts['has_more'] = more
    if truncated:
        facts['truncated'] = True
    coverage = meta.get('coverage')
    if coverage not in ('complete', 'partial'):
        coverage = 'unknown'
    if more or truncated or state == 'partial':
        coverage = 'partial'
    facts['coverage'] = coverage
    return facts


def agent_facts(raw, *, tool_name=None):
    meta = raw.metadata if isinstance(raw.metadata, dict) else {}
    state = raw.status if raw.status in _STATES else 'unknown'
    stage = meta.get('submission_state')
    stage = stage if stage in _STAGES else None
    accepted = meta.get('accepted')
    change = meta.get('change_set')
    completed = meta.get('completed')
    if completed is True and stage in (None, 'accepted', 'submitted') and state == 'success':
        stage = 'completed'
    elif accepted is True and stage is None:
        stage = 'accepted'
    if stage not in _UNCERTAIN and (raw.status == 'confirmation_required' or (
            raw.status == 'success' and isinstance(change, dict)
            and change.get('status') == ChangeSetStatus.AWAITING_APPROVAL)):
        stage = 'confirmation_required'
    negative = stage in ('not_dispatched', 'not_started', 'not_accepted', 'not_submitted')
    if (stage in _UNCERTAIN
            or (negative and (accepted is True or completed is True))
            or (negative and has_child_reference(tool_name, meta))
            or (completed is False and stage == 'completed')
            or (accepted is False and stage in ('accepted', 'submitted', 'partial'))
            or (accepted is False and stage == 'completed' and meta.get('reused') is not True)):
        state = 'unknown'
        stage = 'uncertain' if stage not in _UNCERTAIN else stage
    elif stage in ('accepted', 'submitted'):
        if state not in ('error', 'timeout', 'partial', 'cancelled'):
            state = 'waiting'
    elif stage == 'confirmation_required':
        state = 'waiting'
    elif (accepted is False or completed is False) and not stage and state in ('success', 'empty'):
        state = 'unknown'
    elif stage == 'partial':
        state = 'partial'
    elif stage in ('not_accepted', 'failed'):
        state = 'error'
    elif stage in ('not_started', 'not_dispatched', 'not_submitted'):
        state = 'not_started'
    facts = _coverage(meta, state)
    if state in ('empty', 'success') and facts['coverage'] == 'partial':
        state = 'partial'
    facts.update(business_status=state, dispatch='unknown')
    if stage:
        facts['submission_state'] = stage
    return facts


def tool_facts(result):
    execution = result.execution
    facts = {'coverage': 'unknown', 'business_status': 'unknown'}
    if result.kind == 'agent':
        facts = agent_facts(result.raw, tool_name=result.audit.get('tool_name'))
    elif result.kind == 'form':
        facts.update(business_status='waiting')
    elif result.kind == 'file_read':
        facts.update(business_status='success')
    if execution.status == 'uncertain':
        facts.update(business_status='unknown', submission_state='uncertain')
    elif execution.cancelled:
        facts.update(business_status='cancelled')
    elif execution.status == 'not_started':
        if facts.get('submission_state') in _UNCERTAIN + ('accepted', 'submitted', 'completed', 'partial'):
            facts.update(business_status='unknown', submission_state='uncertain')
        elif result.status == 'confirmation_required':
            facts.update(business_status='waiting', submission_state='confirmation_required')
        else:
            facts.update(business_status='not_started', submission_state='not_dispatched')
    elif execution.status == 'failed':
        facts.update(business_status='timeout' if result.status == 'timeout' else 'error')
    facts['dispatch'] = ('replayed' if execution.replayed else 'cached' if execution.cached
                         else 'started' if execution.handler_started else 'not_started')
    # Correlate only with the originating invocation. Never expose raw audit identifiers,
    # resource locators, user-supplied source labels, file paths or diagnostic context.
    receipt = result.receipt_id
    if isinstance(receipt, str) and receipt:
        facts['source_ref'] = _ref('origin', receipt)
        artifacts = result.artifacts
        if artifacts.file_ref or artifacts.image_url or any(
                isinstance(p, dict) and p.get('failed') is not True for p in artifacts.emit_payloads or ()):
            facts['artifact_ref'] = _ref('outputs', facts['source_ref'])
    if result.audit.get('truncated') is True:
        facts['truncated'] = True
    return facts


def restricted_facts():
    """A narrowed workspace view cannot attest the original item set or expose its handles."""
    return dict(dispatch='unknown', coverage='unknown', business_status='unknown', restricted=True)


def with_facts(content, facts):
    """Keep the original output intact and expose a compact, independent host record."""
    if not facts:
        return content
    marker = json.dumps({'platform_metadata': {'source': 'platform_tool_result', 'state': facts}},
                        ensure_ascii=False, separators=(',', ':'))
    if isinstance(content, list):
        return [*content, {'type': 'text', 'text': marker}]
    return content + '\n' + marker


def project_messages(messages):
    """Attach facts to this sampling copy only. Compact history may have removed the body."""
    projected = []
    for message in messages:
        if message.get('role') == 'assistant' and '_workspace_sources' in message:
            from .resource_access import public_receipt
            message = public_receipt(message)
        if '_business_facts' in message or '_file_listing_archive' in message:
            message = dict(message)
            message.pop('_file_listing_archive', None)
            facts = message.pop('_business_facts', None)
            if message.get('role') == 'tool' and isinstance(facts, dict):
                message['content'] = with_facts(message.get('content') or '', facts)
        projected.append(message)
    return projected
