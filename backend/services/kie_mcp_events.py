"""Task-scoped, read-only push. Redis hints wake readers; committed PostgreSQL is truth."""
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import time
from urllib.parse import urlsplit
from uuid import UUID

from loguru import logger
from core.config import get_settings
from core.redis import RedisClient

WATCH_TTL = 3600


def watch_origin():
    url = urlsplit(get_settings().kie_mcp_callback_base_url or '')
    return f'https://{url.netloc}' if url.scheme == 'https' and url.netloc and not url.username and not url.password else None


def watch_descriptor(local_id):
    """Only in tool-result _meta: no account key, URLs contain no credentials."""
    local_id = str(UUID(local_id))
    settings = get_settings()
    origin = watch_origin()
    if not origin or not settings.kie_mcp_token or len(settings.kie_mcp_token) < 32:
        return None
    expires = int(time.time()) + WATCH_TTL
    message = f'kie-watch-v1:{local_id}:{expires}'
    signature = hmac.new(settings.kie_mcp_token.encode(), message.encode(), hashlib.sha256).digest()
    token = str(expires)+'.'+base64.urlsafe_b64encode(signature).decode().rstrip('=')
    return {'url': origin+'/api/kie-mcp-watch/'+local_id, 'token': token, 'expires_at': expires}


def verify_watch(local_id, token):
    try:
        local_id = str(UUID(str(local_id)))
        expires, signature = token.split('.')
        expires = int(expires)
        now = int(time.time())
        key = get_settings().kie_mcp_token
        if not key or len(key) < 32 or not now < expires <= now + WATCH_TTL:
            return False
        message = f'kie-watch-v1:{local_id}:{expires}'
        expected = base64.urlsafe_b64encode(hmac.new(key.encode(), message.encode(), hashlib.sha256).digest()).decode().rstrip('=')
        return hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, AttributeError):
        return False


def channel(local_id):
    return 'kie-mcp:task-events:'+str(local_id)


async def publish(row):
    if not row:
        return
    try:
        async with asyncio.timeout(.5):
            client = await RedisClient.get_client()
            # No task content or capability is sent through Redis; hints are never authoritative.
            await client.publish(channel(row['id']), str(row['updated_at']))
    except Exception as error:
        logger.debug('kie_mcp_event_publish_unavailable | error_type={}', type(error).__name__)


@asynccontextmanager
async def subscription(local_id):
    pubsub = None
    try:
        async with asyncio.timeout(1):
            client = await RedisClient.get_client()
            pubsub = client.pubsub()
            await pubsub.subscribe(channel(local_id))
    except Exception:
        if pubsub:
            await pubsub.aclose()
        pubsub = None
    try:
        yield pubsub
    finally:
        if pubsub:
            await pubsub.aclose()


async def wait_hint(pubsub, seconds):
    if pubsub is None:
        await asyncio.sleep(min(seconds, 2))
        return
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            async with asyncio.timeout(max(.01, deadline-time.monotonic())+.1):
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=max(.01, deadline-time.monotonic()))
            if message and message['type'] == 'message':
                return
    except Exception:
        # Redis failure must not spin or stop PostgreSQL fallback reads.
        await asyncio.sleep(min(seconds, 2))


async def task_updates(local_id, store, *, max_seconds=60):
    """Subscribe before snapshot, re-read after every hint, repair missed hints every 10s."""
    from services.kie_mcp_task_flow import task_view
    deadline = time.monotonic() + max_seconds
    revision = None
    async with subscription(local_id) as pubsub:
        while time.monotonic() < deadline:
            row = await store.get(local_id)
            if not row:
                return
            if row['updated_at'] != revision:
                revision = row['updated_at']
                yield task_view(row)
            if row['state'] == 'fail' or (row['state'] == 'success' and row['storage_state'] == 'stored'):
                return
            await wait_hint(pubsub, min(10, max(.01, deadline-time.monotonic())))
            yield None  # SSE heartbeat also prevents intermediary idle buffering/timeouts.
