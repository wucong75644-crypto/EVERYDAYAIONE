"""Do not export login material or desktop inference content via diagnostics."""
import logging

# Fixed parent origins for the company QR flow only. Never derive from request headers.
QR_SITE = 'https://everydayai.com.cn'
QR_PARENTS = QR_SITE + ' http://127.0.0.1:18797'
QR_SUCCESS_POLICY = ("default-src 'none'; base-uri 'none'; form-action 'none'; "
                     f"frame-ancestors {QR_PARENTS};")


def _sensitive(target):
    return isinstance(target, str) and any(part in target for part in (
        '/api/auth/', '/api/v1/', '/api/desktop/', '/api/webhook/', '/api/org/desktop/',
    ))


def filter_event(event, hint):
    request = event.get('request') or {}
    if _sensitive(request.get('url')) or _sensitive(event.get('transaction')):
        return None
    return event


class AccessFilter(logging.Filter):
    def filter(self, record):
        # Uvicorn access logs include query parameters even for redirects.
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and _sensitive(args[2]):
            record.args = (*args[:2], args[2].split('?', 1)[0], *args[3:])
        return True


def protect_access_log():
    access = logging.getLogger('uvicorn.access')
    if not any(isinstance(f, AccessFilter) for f in access.filters):
        access.addFilter(AccessFilter())


class ProviderFilter(logging.Filter):
    """Suppress credential-bearing URLs at the HTTP client, before record export."""
    def filter(self, record):
        text = record.getMessage().lower()
        return not any(marker in text for marker in (
            'corpsecret=', 'access_token=', 'taskid=', 'x-oss-signature=', 'signature=',
            '/api/auth/wecom/callback?', '/api/desktop/auth/qr?',
        ))


def protect_http_logs():
    for name in ('httpx', 'httpcore.http11', 'httpcore.http2', 'httpcore.connection',
                 'httpcore.proxy', 'httpcore.http_proxy', 'httpcore.socks_proxy'):
        log = logging.getLogger(name)
        if not any(isinstance(f, ProviderFilter) for f in log.filters):
            log.addFilter(ProviderFilter())
