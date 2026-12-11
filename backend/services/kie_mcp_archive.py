"""Archive-only recovery, classified failures and deduplicated error-monitor alerts."""
from datetime import datetime, timezone
import random

import httpx


class ArchiveFailure(Exception):
    def __init__(self, stage, cause):
        self.stage = stage
        self.cause = cause
        super().__init__('VIDEO_ARCHIVE_'+stage.upper())


def archive_failure(error):
    stage = error.stage if isinstance(error, ArchiveFailure) else 'unknown'
    cause = error.cause if isinstance(error, ArchiveFailure) else error
    status = getattr(getattr(cause, 'response', None), 'status_code', None) or getattr(cause, 'status', None)
    if isinstance(cause, (TimeoutError, httpx.TimeoutException)):
        kind, retryable = 'timeout', True
    elif stage == 'validation' or isinstance(cause, ValueError):
        kind, retryable = 'validation_failed', False
    elif status in (401, 403):
        kind, retryable = 'source_access_denied' if stage=='download' else 'storage_access_denied', False
    elif status in (404, 410) and stage=='download':
        kind, retryable = 'source_unavailable', False
    elif status == 429 or (isinstance(status, int) and status >= 500):
        kind, retryable = 'remote_service_unavailable', True
    else:
        kind, retryable = 'io_failure', True
    return {'stage': stage, 'code': kind, 'retryable': retryable,
            'message': {'download': '源视频下载失败', 'upload': 'OSS上传失败',
                        'lookup': 'OSS对象检查失败', 'validation': '视频或存储凭证校验失败',
                        'configuration': '存储初始化失败'}.get(stage, '视频归档暂未完成')}


def failure_state(previous, error, now=None):
    now = now or datetime.now(timezone.utc)
    first = previous.get('first_failure_at') or now.isoformat()
    count = previous.get('attempts', 0)+1
    failure = archive_failure(error)
    age = (now-datetime.fromisoformat(first)).total_seconds()
    alert = dict(previous.get('alert') or {})
    reason = 'non_retryable_error' if not failure['retryable'] else 'retry_threshold' if count>=3 else 'time_threshold' if age>=300 else None
    last = alert.get('last_reported_at')
    emit = bool(reason and (not last or (now-datetime.fromisoformat(last)).total_seconds()>=1800))
    if reason:
        alert.update(active=True, reason=reason)
    if emit:
        alert.update(raised_at=alert.get('raised_at') or now.isoformat(), last_reported_at=now.isoformat(),
                     channel='error_monitor', delivery='queued_on_log_emit')
    delay = min(300, 15*2**min(count-1, 5)) + random.uniform(0, 5)
    if not failure['retryable']:
        delay = 300
    return {'attempts': count, 'first_failure_at': first, 'last_failure_at': now.isoformat(),
            'last_failure': failure, 'alert': alert}, delay, emit


def recovered_state(previous):
    if not previous:
        return {}
    alert = dict(previous.get('alert') or {})
    if alert.get('active'):
        alert.update(active=False, resolved_at=datetime.now(timezone.utc).isoformat())
    return {**previous, 'recovered_at': datetime.now(timezone.utc).isoformat(), 'alert': alert}
