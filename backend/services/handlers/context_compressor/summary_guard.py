"""Short website summary leases. Never cache a prompt, model output or identity."""
import asyncio
import hashlib
import json
import secrets
from time import monotonic
from threading import Lock

from core.redis import RedisClient

_local: dict[str, float] = {}
_mutex = Lock()
_FINISH = """
if redis.call('get',KEYS[1]) == ARGV[1] then
  redis.call('set',KEYS[1],'cooldown','EX',ARGV[2])
end
"""


async def guarded_summary(scope, purpose, generate):
    """Coalesce one authenticated conversation per purpose; never replay an answer."""
    if scope is None:
        return None
    org, user, conversation = scope
    if not user or not conversation:
        return None
    material = json.dumps([purpose, org, user, conversation], default=str).encode()
    key = "website:summary:" + hashlib.sha256(material).hexdigest()
    now = monotonic()
    with _mutex:
        if _local.get(key, 0) > now:
            return None
        if len(_local) >= 4096:
            for expired in [k for k, until in _local.items() if until <= now]:
                del _local[expired]
            if len(_local) >= 4096:
                return None
        _local[key] = now + 180
    owner = secrets.token_hex(16)
    acquired = False
    cooldown = 60
    try:
        try:
            async with asyncio.timeout(0.5):
                redis = await RedisClient.get_client()
                acquired = await redis.set(key, owner, ex=180, nx=True)
            if not acquired:
                cooldown = 3
                return None
        except Exception:
            return None  # no distributed coordination: deterministic archive only
        async with asyncio.timeout(90):
            result = await generate()
        if result:
            cooldown = 10
        return result
    finally:
        with _mutex:
            _local[key] = monotonic() + cooldown
        if acquired:
            try:
                async with asyncio.timeout(0.5):
                    await redis.eval(_FINISH, 1, key, owner, cooldown)
            except Exception:
                pass  # lease outlasts the model deadline plus failure backoff
