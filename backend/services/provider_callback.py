"""Native, server-owned provider callback addresses."""
from urllib.parse import quote

from loguru import logger


def provider_callback_url(settings, provider_value: str) -> str | None:
    base_url = getattr(settings, 'callback_base_url', None)
    if not base_url:
        return None
    token = getattr(settings, 'callback_token', None)
    if not token:
        logger.error('Webhook callback disabled: CALLBACK_TOKEN is not configured | provider={}', provider_value)
        return None
    return f"{base_url.rstrip('/')}/api/webhook/{provider_value}?token={quote(token, safe='')}"
