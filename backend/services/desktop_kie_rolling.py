"""One conditional Claude history breakpoint per eligible personal branch."""
import asyncio
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from services.desktop_kie_models import KIE_CHATS
from services.desktop_kie_prefix import Point, mark, snapshot
from services.model_cache_policy import Ticket, _digest

# Reuse the personal Redis key and owner so old and new workers cannot write
# concurrently. A dropped receipt leaves the lease intact. Redis TIME is shared.
_ACQUIRE = """
local k=KEYS[1]
if redis.call('HEXISTS',k,'pause')==1 then
  redis.call('EXPIRE',k,3600)
  return {'temporarily_suspended'}
end
if redis.call('HEXISTS',k,'owner')==1 then return {'concurrent_write'} end
if redis.call('HGET',k,'last')==ARGV[2] or redis.call('HGET',k,'prior')==ARGV[2] then
  return {'duplicate_order'}
end
local now=tonumber(redis.call('TIME')[1])
local state=redis.call('HGET',k,'rolling') or ''
if now-tonumber(redis.call('HGET',k,'updated') or '0')>=300 then state='' end
-- Move the previous snapshot into the active request. Only a lease survives
-- lost receipts. Unsent attempts conservatively need fresh observations.
redis.call('HDEL',k,'rolling','updated')
redis.call('HSET',k,'owner',ARGV[1])
redis.call('EXPIRE',k,3600)
return {'ok',state}
"""
# Only explicit attempts need the second gate. A random nonce (never a
# history digest) ties an unpaid premium to the one branch allowed to read it
# back. Ordinary observations in all other branches proceed independently.
_COST_LEASE = """
if redis.call('HGET',KEYS[1],'owner')~=ARGV[1] then return 'unavailable' end
local gate=redis.call('GET',KEYS[2])
local prior=redis.call('HGET',KEYS[1],'unrepaid')
if gate and (not prior or gate~='debt:'..prior) then
  if string.sub(gate,1,5)=='busy:' then return 'concurrent_write' end
  return 'employee_unrepaid'
end
redis.call('SET',KEYS[2],'busy:'..ARGV[1],'EX',3600)
return 'ok'
"""
_ABANDON = """
local k=KEYS[1]
if redis.call('HGET',k,'owner')~=ARGV[1] then return 0 end
local prior=redis.call('HGET',k,'unrepaid')
local gate=redis.call('GET',KEYS[2])
if gate=='busy:'..ARGV[1] then
  if prior then redis.call('SET',KEYS[2],'pause','EX',3600)
  else redis.call('DEL',KEYS[2]) end
end
redis.call('HDEL',k,'owner','unrepaid')
if prior then
  redis.call('HSET',k,'pause','unrepaid_abandon')
  redis.call('EXPIRE',k,3600)
else
  redis.call('EXPIRE',k,300)
end
return 1
"""
_COMMIT = """
local k=KEYS[1]
if redis.call('HGET',k,'owner')~=ARGV[1] then return 0 end
if ARGV[6]=='1' then
  if redis.call('GET',KEYS[2])~='busy:'..ARGV[1] then return 0 end
  if ARGV[4]~='' then redis.call('SET',KEYS[2],'pause','EX',3600)
  elseif ARGV[5]=='1' then redis.call('SET',KEYS[2],'debt:'..ARGV[1],'EX',3600)
  else redis.call('DEL',KEYS[2]) end
end
redis.call('HDEL',k,'owner','prefix','observed','seen','unrepaid')
redis.call('HSET',k,'prior',redis.call('HGET',k,'last') or '', 'last',ARGV[3])
if ARGV[4]~='' then
  redis.call('HSET',k,'pause',ARGV[4])
  redis.call('EXPIRE',k,3600)
else
  if ARGV[5]=='1' then redis.call('HSET',k,'unrepaid',ARGV[1]) end
  redis.call('HSET',k,'rolling',ARGV[2],'updated',redis.call('TIME')[1])
  redis.call('EXPIRE',k,300)
end
return 1
"""


def enabled(model):
    from core.config import get_settings
    return model in ('claude-sonnet-5-6', 'claude-haiku-5-5') and model in {
        key.strip() for key in get_settings().kie_rolling_cache_models.split(',')
    }


@dataclass
class RollingTicket(Ticket):
    target: Point | None = field(default=None, repr=False)
    state: dict = field(default_factory=dict, repr=False)
    observation: str = field(default='', repr=False)
    model: str = ''
    feedback: str = 'unknown'
    cost_key: str = field(default='', repr=False)

    async def abandon(self):
        client, self.redis = self.redis, None
        if client is None:
            return
        try:
            async with asyncio.timeout(.25):
                await client.eval(_ABANDON, 2, self.key, self.cost_key, self.owner)
        except Exception:
            self.feedback = 'unavailable'  # conservative expiry; never retry inference

    def select(self, previous, points, diagnostic):
        # A bounded list of chained digests finds the last unchanged whole block.
        current = {p.digest: p for p in points}
        prior = previous.get('points', [])
        shared = next((current[d] for d in reversed(prior) if d in current), None)
        append = bool(shared and shared.digest == prior[-1])
        seen = previous.get('seen', 0) if append else 0
        # No client signal can prove compaction. Treat edits, changed tools and
        # summary replacement identically. Start a new cost window only after
        # the last write was followed by a healthy, paid-back read. Never use
        # savings from the previous window to subsidize another cold write.
        changed = bool(prior and not append)
        restart = (changed and previous.get('repaid') is True
                   and previous.get('delta', 1) <= 0 and not previous.get('poor'))
        observations = previous.get('observations', 2)
        if changed:
            unstable = previous.get('changed') and previous.get('seen', 0) < 3
            observations = 4 if unstable else 2
        self.state = dict(points=list(current), seen=seen + 1,
                          observations=observations, changed=changed or previous.get('changed', False),
                          marked=False if restart else previous.get('marked', False),
                          delta=0 if restart else previous.get('delta', 0),
                          poor=0 if restart else previous.get('poor', 0))
        diagnostic.update(scope='personal', turn=previous.get('turn', 0) + 1,
                          matched_chars=shared.length if shared else 0,
                          boundary=shared.kind if shared else 'none',
                          change='initial' if not prior else 'changed' if not append else
                          'unchanged' if shared == points[-1] else 'append')
        self.state['turn'] = diagnostic['turn']
        diagnostic['observations_required'] = observations
        if changed:
            self.reason = 'history_changed'
        elif seen < observations:
            self.reason = 'insufficient_reuse'
        elif shared.length < 8192 or previous.get('tokens', 0) < 4096:
            self.reason = 'insufficient_prefix'
        else:
            self.enabled, self.target, self.reason = True, shared, 'eligible'
        diagnostic['reason'] = self.reason

    def verify(self, payload):
        if not enabled(self.model) or payload.get('model') != self.model:
            return False
        points = snapshot(payload)
        if [p.digest for p in points] != self.state['points']:
            return False
        return not self.enabled or (self.target in points and mark(payload, self.target))

    def assess(self, usage, cost):
        details = usage.get('prompt_tokens_details') or {}
        read, write = details.get('cached_tokens'), details.get('cache_creation_input_tokens')
        total, output = usage['prompt_tokens'], usage['completion_tokens']
        if (any(type(n) is not int or n < 0 for n in (read, write, total, output))
                or read + write > total or not total):
            return 'unknown'
        self.state['tokens'] = total
        if not self.enabled:
            if self.state['marked']:
                return 'prefix_changed_after_write'
            return 'implicit' if read or write else ''
        if not read and (self.state['marked'] or not write):
            return 'zero_reuse'
        spec = KIE_CHATS[self.model]
        # Compare actual microcredits to uncached input + output. A single cold
        # write may carry a premium. Require payback on the next marked receipt.
        baseline = total * spec.input_rate + output * spec.output_rate
        delta = cost * Decimal(1_000_000) - baseline
        self.state['delta'] += int(delta)
        if self.state['marked'] and (self.state['delta'] > 0 or delta > 0):
            return 'negative_savings'
        if not read and delta > write * (spec.explicit_write_rate + spec.estimated_write_buffer
                                         - spec.input_rate) + 10000:
            return 'excessive_premium'
        poor = write * 5 >= total * 4 or (read > 0 and read * 5 < total)
        self.state['poor'] = self.state['poor'] + 1 if poor else 0
        # A partial hit on the very first marked call is not evidence that
        # our purchased prefix survived. Require a subsequent actual read.
        self.state['repaid'] = bool(self.state['marked'] and read and not poor
                                    and delta <= 0 and self.state['delta'] <= 0)
        self.state['marked'] = True
        return 'poor_reuse' if self.state['poor'] >= 2 else ''

    async def report(self, usage, cost):
        client, self.redis = self.redis, None
        if client is None:
            return
        try:
            pause = self.assess(usage, cost)
            async with asyncio.timeout(.25):
                saved = await client.eval(_COMMIT, 2, self.key, self.cost_key, self.owner,
                                          json.dumps(self.state), self.observation, pause,
                                          int(self.state['marked'] and not self.state.get('repaid')),
                                          int(self.enabled))
            if saved:
                self.feedback = pause or 'continue'
        except Exception:
            # A failed observation never changes a completed inference.
            self.feedback = 'unavailable'


async def acquire(scope, model, payload, observation_id, diagnostic):
    from core.redis import RedisClient

    diagnostic.update(scope='personal', reason='unavailable')
    ticket = RollingTicket(key='model:prefix:v1:' + _digest(scope), owner=uuid.uuid4().hex,
                           observation=_digest(observation_id), model=model,
                           cost_key='model:kie-cost:v1:' + _digest(scope[:3] + scope[4:]))
    try:
        points = await asyncio.to_thread(snapshot, payload, diagnostic)
        if not points:
            diagnostic['reason'] = diagnostic.get('rejection_reason', 'empty_prefix')
            return None
        async with asyncio.timeout(.25):
            ticket.redis = await RedisClient.get_client()
            status, *rows = await ticket.redis.eval(_ACQUIRE, 1, ticket.key, ticket.owner, ticket.observation)
        if status != 'ok':
            diagnostic['reason'] = status
            return None
        previous = json.loads(rows[0] or '{}')
        ticket.select(previous, points, diagnostic)
        if ticket.enabled:
            async with asyncio.timeout(.25):
                status = await ticket.redis.eval(_COST_LEASE, 2, ticket.key, ticket.cost_key, ticket.owner)
            if status != 'ok':
                ticket.enabled, ticket.target, ticket.reason = False, None, status
                diagnostic['reason'] = status
                # A blocked read of a previously healthy branch is an ordinary
                # observation, not a failed follow-up or a reusable subsidy.
                if previous.get('repaid') is True:
                    ticket.state.update(marked=False, delta=0, poor=0)
        return ticket
    except (Exception, asyncio.CancelledError) as error:
        await ticket.abandon()
        if isinstance(error, asyncio.CancelledError):
            raise
        return None
