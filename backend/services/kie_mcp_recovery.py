"""Conservative recovery policy. Unknown billing or submission never authorizes a POST."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import random
import re

MAX_ATTEMPTS = 3


def credits(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def safe_message(value):
    if not isinstance(value, str):
        return ''
    value = re.sub(r'https?://\S+', '[URL]', value)
    value = re.sub(r'(?i)(bearer\s+|(?:token|api[_-]?key|authorization)\s*[:=]\s*)\S+', r'\1[REDACTED]', value)
    return ' '.join(value.split())[:600]


def failure_details(record):
    code = str(record.get('failCode') or '')
    code = code if re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', code) else 'unknown'
    message = safe_message(record.get('failMsg'))
    text = message.lower()
    # Denials win over transient-looking codes or text. Never rewrite prompts to evade moderation.
    if any(s in text for s in ('nsfw', 'moderation', 'safety', 'policy', 'sensitive', '审核', '违规')):
        category = 'content_rejected'
    elif any(s in text for s in ('credit', 'balance', 'quota', 'unauthorized', 'api key', '余额', '鉴权')):
        category = 'account_or_balance'
    elif (any(s in text for s in ('image fetch failed', 'failed to download image', 'image download failed'))
          and not any(s in text for s in ('invalid', 'unsupported', 'format', 'parameter'))):
        category = 'image_fetch_failure'
    elif any(s in text for s in ('invalid', 'unsupported', 'download', 'fetch', 'format', 'parameter', '素材', '参数')):
        category = 'invalid_input_or_media'
    elif code in ('500', '502', '503', '504') and any(s in text for s in (
            'internal error', 'internal server error', 'service is busy', 'server is busy',
            'temporarily unavailable', 'service unavailable', 'overloaded', 'internalerror',
            'timed out', 'timeout', 'connection error', '繁忙', '内部错误')):
        category = 'transient_provider_failure'
    else:
        category = 'unknown_provider_failure'
    charge = credits(record.get('creditsConsumed'))
    return {'provider_code': code, 'provider_message': message, 'category': category,
            'retryable': category in ('transient_provider_failure', 'image_fetch_failure'),
            'charge_status': 'unknown' if charge is None else 'zero_confirmed' if charge == 0 else 'charged'}


def retry_stop_reason(row, failure):
    amounts = [credits(a.get('credits_consumed')) for a in row.get('attempt_history', [])]
    amounts.append(credits(row.get('credits_consumed')))
    if any(c is None for c in amounts):
        return 'billing_unknown'
    if any(c != 0 for c in amounts):
        return 'previous_attempt_charged'
    if not failure.get('retryable'):
        return 'non_retryable_failure'
    if row.get('attempt_number', 1) >= MAX_ATTEMPTS:
        return 'retry_limit_reached'
    if failure.get('category') == 'image_fetch_failure':
        if any(a.get('media_repaired') for a in row.get('attempt_history', [])):
            return 'media_repair_exhausted'
        from services.kie_mcp_media_repair import image_sources
        if not image_sources(row['payload']):
            return 'no_repairable_image'
    return pricing_stop_reason(row)


def pricing_stop_reason(row):
    from services.kie_video_pricing import PRICING_VERSION
    policy = row.get('retry_policy') or {}
    if policy.get('status') != 'complete' or policy.get('confidence') != 'public_rate_estimate':
        return 'retry_price_unknown'
    try:
        if policy.get('pricing_version') != PRICING_VERSION or datetime.now(timezone.utc) >= datetime.fromisoformat(policy['expires_at']):
            return 'retry_price_stale'
    except (KeyError, ValueError, TypeError):
        return 'retry_price_unknown'
    cost, ceiling = credits(policy.get('estimated_credits')), credits(policy.get('max_estimated_credits'))
    if cost is None or ceiling is None:
        return 'retry_price_unknown'
    if cost > ceiling:
        return 'retry_budget_exceeded'
    return None


def retry_delay(attempt_number):
    return 30 * 2 ** (attempt_number - 1) + random.uniform(0, 5)


def recovery_view(row):
    history = row.get('attempt_history') or []
    amounts = [credits(a.get('credits_consumed')) for a in history] + [credits(row.get('credits_consumed'))]
    complete = all(c is not None for c in amounts)
    known = sum((c for c in amounts if c is not None), Decimal(0))
    state, error = row['state'], row.get('error_code')
    status = {'retry_wait': 'retry_scheduled', 'submission_unknown': 'submission_unknown',
              'fail': 'stopped', 'success': 'completed'}.get(state, 'monitoring')
    if state == 'success' and row['storage_state'] != 'stored':
        status = 'archive_retry'
    elif error == 'PROVIDER_QUERY_RETRY' and state not in ('fail', 'success', 'retry_wait'):
        status = 'query_retry'
    next_at = row.get('next_check_at')
    guidance = 'Continue waiting on this task; never create a replacement request. Unknown billing blocks generation retries.'
    if status == 'stopped':
        guidance = 'Automatic recovery stopped. Report failure, stop_reason and known costs; do not recreate or switch models without explicit authorization.'
    elif status == 'completed':
        guidance = 'Generation completed. Deliver the URL and finish immediately. Do not query, wait, open another player or perform unrequested quality review.'
    elif status == 'archive_retry':
        guidance = 'Generation succeeded. Deliver the preview and finish immediately; only permanent storage is retrying. Current URLs may be temporary. Do not regenerate.'
    return {'status': status, 'attempt_number': row.get('attempt_number', 1),
            'max_attempts': MAX_ATTEMPTS, 'automatic_model_switch': False,
            'next_retry_at': next_at.isoformat() if next_at and status in ('retry_scheduled', 'query_retry', 'archive_retry') else None,
            'stop_reason': row.get('retry_stop_reason'),
            'known_total_credits': float(known), 'total_credits': float(known) if complete else None,
            'billing_status': 'known' if complete else 'unknown',
            'attempt_history': history,
            'guidance': guidance}
