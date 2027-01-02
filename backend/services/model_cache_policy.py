"""Admission for optional paid prefix writes. Never caches model responses or content."""
import asyncio
import hashlib
import json
from dataclasses import dataclass

import anyio
from loguru import logger

# One bounded record per authenticated scope. A changed prefix must establish
# reuse from scratch; it cannot reset the circuit or displace an in-flight write.
_ADMIT = """
local k = KEYS[1]
if redis.call('HGET',k,'pause') then
  redis.call('EXPIRE',k,3600)
  return -1
end
if redis.call('HGET',k,'owner') then return -2 end
if redis.call('HGET',k,'prefix') ~= ARGV[1] then
  redis.call('HSET',k,'prefix',ARGV[1],'seen',0,'observed',0)
end
if ARGV[3] ~= '' then
  if redis.call('HGET',k,'last') == ARGV[3] or redis.call('HGET',k,'prior') == ARGV[3] then return -3 end
  redis.call('HSET',k,'prior',redis.call('HGET',k,'last') or '', 'last',ARGV[3])
end
local n = redis.call('HINCRBY',k,'seen',1)
redis.call('EXPIRE',k,300)
if n < 3 or (ARGV[4] == '1' and tonumber(redis.call('HGET',k,'observed') or '0') < 2) then return 1 end
redis.call('HSET',k,'owner',ARGV[2])
redis.call('EXPIRE',k,3600)
return 2
"""
_REPORT = """
local k = KEYS[1]
if redis.call('HGET',k,'prefix') ~= ARGV[1] then return 0 end
if ARGV[2] ~= '' then
  if redis.call('HGET',k,'owner') ~= ARGV[2] then return 0 end
  redis.call('HDEL',k,'owner')
elseif redis.call('HGET',k,'owner') then return 0 end
if ARGV[3] == 'miss' then
  if redis.call('HINCRBY',k,'miss',1) >= 2 then
    redis.call('HSET',k,'pause','repeated_write')
  end
elseif ARGV[3] == 'hit' then
  redis.call('HDEL',k,'miss')
elseif ARGV[3] == 'observe' then
  if ARGV[4] == '' then
    redis.call('HINCRBY',k,'observed',1)
  elseif tonumber(redis.call('HGET',k,'observed') or '0') < 2 then
    local first = redis.call('HGET',k,'observer')
    if not first then
      redis.call('HSET',k,'observer',ARGV[4],'observed',1)
    elseif first ~= ARGV[4] then
      redis.call('HSET',k,'observed',2)
      redis.call('HDEL',k,'observer')
    end
  end
else
  redis.call('HSET',k,'pause',ARGV[3])
end
if redis.call('HGET',k,'pause') then
  redis.call('EXPIRE',k,3600)
  return 1
end
redis.call('EXPIRE',k,300)
return 0
"""


def beneficial(ordinary, write, read, reuse, *, alternative=None):
    """Same currency and token unit; write includes first input."""
    return (reuse > 0 and ordinary > 0 and write > 0 and read >= 0 and
            write + reuse * read < min((1 + reuse) * ordinary,
                                       alternative if alternative is not None else (1 + reuse) * ordinary))


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _decision(total, details, enabled):
    read = details.get('cached_tokens')
    created = details.get('cache_creation_input_tokens')
    if type(total) is not int or total <= 0 or type(read) is not int or not 0 <= read <= total:
        return 'unknown'
    if not enabled:
        # Keep any demonstrated automatic reuse. Never apply Flash rates
        # to Kie or assume missing measurements imply zero cost.
        return 'implicit' if read or created else 'observe'
    if type(created) is not int or not 0 <= created <= total-read:
        return 'unknown'
    # A valid first write may be a small fraction of a long private suffix.
    # Treat any zero-read write as an initial miss, and suspend on repetition.
    if (read == 0 and created > 0) or created * 5 >= total * 4:
        return 'miss'
    if read > 0 and created <= read:
        return 'hit'
    return 'poor_reuse'


@dataclass
class Ticket:
    enabled: bool = False
    redis: object = None
    key: str = ''
    prefix: str = ''
    owner: str = ''
    observer: str = ''

    reason: str = 'unavailable'

    async def abandon(self):
        """Only before dispatch. A lost post-dispatch receipt must retain the lock."""
        client, self.redis = self.redis, None
        if client is None or not self.owner:
            return
        try:
            async with asyncio.timeout(.25):
                await client.eval("""
                if redis.call('HGET',KEYS[1],'owner') == ARGV[1] then
                  redis.call('HDEL',KEYS[1],'owner')
                  if redis.call('HDEL',KEYS[1],'unrepaid')==1 then
                    redis.call('HSET',KEYS[1],'pause','unrepaid_abandon')
                    redis.call('EXPIRE',KEYS[1],3600)
                  else
                    redis.call('EXPIRE',KEYS[1],300)
                  end
                end
                return 0
                """, 1, self.key, self.owner)
        except Exception:
            logger.warning('Unsent cache reservation will expire')

    async def finish(self, total, details):
        client, self.redis = self.redis, None
        if client is None:
            return
        try:
            outcome = _decision(total, details or {}, self.enabled)
            async with asyncio.timeout(.25):
                paused = await client.eval(_REPORT, 1, self.key, self.prefix, self.owner, outcome, self.observer)
            if paused:
                logger.info('Paid cache suspended | reason={}', outcome)
        except Exception:
            logger.warning('Cache feedback unavailable; no model retry')


async def reserve(scope: tuple[str, ...], prefix: str, *, observation_id='', observe_usage=False, observer='') -> Ticket:
    if not prefix or not scope or not all(scope):
        return Ticket()
    pending = Ticket()
    try:
        from core.redis import RedisClient
        import uuid
        key = 'model:prefix:v1:' + _digest(scope)
        digest, owner = _digest(prefix), uuid.uuid4().hex
        async with asyncio.timeout(.25):
            client = await RedisClient.get_client()
            # Redis may commit even if its reply never reaches us. Keep the
            # exact owner token available until this pre-dispatch call returns.
            pending = Ticket(redis=client, key=key, owner=owner)
            state = await client.eval(_ADMIT, 1, key, digest, owner,
                                      _digest(observation_id) if observation_id else '', int(observe_usage))
        if state in (1, 2):
            return Ticket(state == 2, client, key, digest, owner if state == 2 else '', observer,
                          'eligible' if state == 2 else 'insufficient_reuse')
        return Ticket(reason={-1: 'temporarily_suspended', -2: 'concurrent_write',
                              -3: 'duplicate_order'}.get(state, 'unavailable'))
    except (Exception, asyncio.CancelledError) as error:
        # The owner check is atomic. Another caller's lease and any lock held
        # after a possible model submission must remain untouched.
        with anyio.CancelScope(shield=True):
            await pending.abandon()
        if isinstance(error, asyncio.CancelledError):
            raise
        logger.warning('Cache admission unavailable; using ordinary input')
    return Ticket()
