"""Short-lived, owner-scoped admission for expanded desktop chat requests."""
import asyncio
import hashlib
import re
from pathlib import Path
from uuid import uuid4

import anyio

from core.redis import RedisClient
from services.desktop_inference import InferenceError

_SLOT = "desktop.expanded_chat"
_POOL = "desktop:chat:expanded:v1"
# One sorted set across workers. Use Redis time, never renew an expired owner.
_ADMIT = """
local k=KEYS[1]
local now=tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE',k,'-inf',now)
if ARGV[2]=='renew' then
  if not redis.call('ZSCORE',k,ARGV[1]) then return 0 end
else
  if redis.call('ZCARD',k)>=tonumber(ARGV[2]) then return 0 end
  for _,owner in ipairs(redis.call('ZRANGE',k,0,-1)) do
    if string.sub(owner,1,64)==string.sub(ARGV[1],1,64) then return 0 end
  end
end
redis.call('ZADD',k,now+90,ARGV[1])
redis.call('EXPIRE',k,100)
return 1
"""


def available_mib():
    try:
        with Path('/proc/meminfo').open() as stats:
            for line in stats:
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    # The isolated macOS development environment has no /proc.
    try:
        import psutil
        return psutil.virtual_memory().available >> 20
    except Exception:
        return 0


def busy():
    return InferenceError(503, 'media_capacity', '大请求处理繁忙，请稍后重试')


async def _renew(client, owner):
    while True:
        await asyncio.sleep(25)
        try:
            async with asyncio.timeout(1):
                if not await client.eval(_ADMIT, 1, _POOL, owner, 'renew'):
                    return
        except Exception:
            # Do not interrupt or replay a dispatched inference. The local
            # worker slot remains held through ASGI completion.
            continue


async def acquire(scope, user_id):
    free = available_mib()
    if free < 1536:
        raise busy()
    owner = hashlib.sha256(str(user_id).encode()).hexdigest() + uuid4().hex
    client = None
    try:
        async with asyncio.timeout(1):
            client = await RedisClient.get_client()
            if not await client.eval(_ADMIT, 1, _POOL, owner, 2 if free >= 2048 else 1):
                raise busy()
        scope[_SLOT] = (client, owner, asyncio.create_task(_renew(client, owner)))
    except InferenceError:
        raise
    except (Exception, asyncio.CancelledError) as exc:
        if client is not None:
            with anyio.CancelScope(shield=True):
                await _remove(client, owner)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise busy() from None


async def _remove(client, owner):
    try:
        async with asyncio.timeout(1):
            await client.zrem(_POOL, owner)
    except Exception:
        pass  # Redis expiry bounds an unacknowledged release.


async def release(scope):
    held = scope.pop(_SLOT, None)
    if held:
        client, owner, heartbeat = held
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        await _remove(client, owner)


# Bound object amplification before Python JSON and schema materialization.
# Ignore punctuation in strings, including escaped quotes in tool output.
_STRUCT = re.compile(rb'["{}\[\],:]')
_STR = re.compile(rb'["\\]')


def check_structure(raw, tokens=0):
    if b'\x00' in raw:
        raise ValueError('UTF-8 required')
    pos = depth = 0
    quoted = False
    while match := (_STR if quoted else _STRUCT).search(raw, pos):
        pos = match.end()
        char = match[0]
        if char == b'\\':
            pos += 1
        elif char == b'"':
            quoted = not quoted
        else:
            tokens += 1
            depth += (char in (b'{', b'[')) - (char in (b'}', b']'))
            if tokens > 100_000 or depth > 64:
                raise ValueError('Excessive JSON structure')
    return tokens


def check_arguments(messages, tokens):
    """Claude materializes arguments as JSON. Share the outer envelope budget."""
    for message in messages:
        for call in message.tool_calls or ():
            tokens = check_structure(call.function.arguments.encode(), tokens)
