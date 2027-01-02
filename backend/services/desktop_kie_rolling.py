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
-- One short-lived observation for the employee/model, without any chat
-- history. Only first-system boundaries (including tools) can participate.
local base=KEYS[2]
local mode=''
if ARGV[3]~='' and redis.call('HGET',base,'digest')==ARGV[3] then
  if redis.call('HGET',base,'multiple')=='1' then mode='observed' end
  if now-tonumber(redis.call('HGET',base,'read_at') or '0')<180 then mode='warm' end
end
return {'ok',state,mode}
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
local base=KEYS[3]
if ARGV[4]=='' and ARGV[7]~='' then
  if redis.call('HGET',base,'digest')~=ARGV[7] then
    redis.call('DEL',base)
    redis.call('HSET',base,'digest',ARGV[7],'first',k)
  elseif redis.call('HGET',base,'first')~=k then
    redis.call('HSET',base,'multiple',1)
  end
  if ARGV[8]=='1' then redis.call('HSET',base,'read_at',redis.call('TIME')[1]) end
  redis.call('EXPIRE',base,300)
elseif ARGV[4]~='' then
  redis.call('DEL',base)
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
    base_digest: str = field(default='', repr=False)

    @property
    def base_key(self):
        return 'model:kie-base:v1:' + self.cost_key.rsplit(':', 1)[-1]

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

    def select_base(self, previous, points, mode, diagnostic, sectioned):
        # No previous user/assistant/tool block can become a cross-chat
        # checkpoint. A cold base needs two different branches AND normal
        # branch admission. After a paid-back base read another new branch
        # can try that boundary immediately. Never skip a history reset.
        if not self.base_digest:
            return
        same_base = previous.get('points', [])[:1] == [self.base_digest]
        self.state['base_seen'] = previous.get('base_seen', 1) + 1 if same_base else 1
        # A changed second system block never authorizes marking the new suffix.
        # Preserve any outstanding premium instead of restarting its cost window.
        partial = (sectioned and diagnostic['change'] == 'changed' and same_base and len(points) > 1
                   and points[1].kind == 'system' and diagnostic['matched_chars'] == points[0].length
                   and self.state['base_seen'] >= 3 and previous.get('tokens', 0) >= 4096
                   and (not previous.get('marked') or previous.get('base_pending') is not None))
        if diagnostic['change'] == 'changed' and not partial:
            return
        if partial:
            self.state.update(marked=previous.get('marked', False), delta=previous.get('delta', 0),
                              poor=previous.get('poor', 0))
        follow = previous.get('marked') and (previous.get('base_pending')
                                            or (previous.get('base_pending') is False and not self.enabled)
                                            or previous.get('warm_attempt'))
        cold = self.enabled and mode in ('observed', 'warm') and not previous.get('marked')
        warm = mode == 'warm' and not previous
        if not (partial or follow or cold or warm):
            # Only the immediate transition from a repaid base to an
            # unchanged private history gets a single fresh cost window.
            if (self.enabled and self.target.message >= 0 and previous.get('repaid')
                    and previous.get('base_pending') is False):
                self.state['promotion'] = True
                self.state['delta'] = 0
            return
        self.enabled, self.target, self.reason = True, points[0], 'eligible'
        self.state['base_pending'] = True
        self.state['warm_attempt'] = warm
        diagnostic.update(boundary='system', matched_chars=self.target.length, reason=self.reason)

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
        if not read and (self.state['marked'] or not write or self.state.get('warm_attempt')):
            return 'zero_reuse'
        spec = KIE_CHATS[self.model]
        # Compare actual microcredits to uncached input + output. A single cold
        # write may carry a premium. Require payback on the next marked receipt.
        baseline = total * spec.input_rate + output * spec.output_rate
        delta = cost * Decimal(1_000_000) - baseline
        self.state['delta'] += int(delta)
        promotion = self.state.get('promotion') and read and write
        if self.state['marked'] and not promotion and (self.state['delta'] > 0 or delta > 0):
            return 'negative_savings'
        premium = write * (spec.explicit_write_rate + spec.estimated_write_buffer - spec.input_rate)
        if (not read or promotion) and delta > premium + 10000:
            return 'excessive_premium'
        # A system-only checkpoint can't cover a long private suffix. Judge
        # read-only hits by savings until the history checkpoint takes over.
        base_saving = self.state.get('base_pending') and read and not write and delta < 0
        poor = write * 5 >= total * 4 or (0 < read * 5 < total and not base_saving)
        self.state['poor'] = self.state['poor'] + 1 if poor else 0
        # A partial hit on the very first marked call is not evidence that
        # our purchased prefix survived. Require a subsequent actual read.
        # A previously paid-back system hit with no new writes has no
        # premium to collect. It must not lock other conversations.
        paid = self.state['marked'] or (self.state.get('warm_attempt') and not write)
        self.state['repaid'] = bool(paid and read and not poor
                                    and delta <= 0 and self.state['delta'] <= 0)
        self.state['marked'] = True
        if self.state.get('base_pending') and self.state['repaid']:
            self.state['base_pending'] = False
        return 'poor_reuse' if self.state['poor'] >= 2 else ''

    async def report(self, usage, cost):
        client, self.redis = self.redis, None
        if client is None:
            return
        try:
            pause = self.assess(usage, cost)
            async with asyncio.timeout(.25):
                observed = self.state.get('tokens', 0) >= 4096
                healthy_base = (self.enabled and self.target.digest == self.base_digest
                                and self.state.get('repaid') is True)
                saved = await client.eval(_COMMIT, 3, self.key, self.cost_key, self.base_key, self.owner,
                                          json.dumps(self.state), self.observation, pause,
                                          int(self.state['marked'] and not self.state.get('repaid')),
                                          int(self.enabled), self.base_digest if observed else '',
                                          int(healthy_base))
            if saved:
                self.feedback = pause or 'continue'
        except Exception:
            # A failed observation never changes a completed inference.
            self.feedback = 'unavailable'


async def acquire(scope, model, payload, observation_id, diagnostic, *, sectioned=False):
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
        if points[0].kind == 'system' and points[0].length >= 8192:
            ticket.base_digest = points[0].digest
        async with asyncio.timeout(.25):
            ticket.redis = await RedisClient.get_client()
            status, *rows = await ticket.redis.eval(_ACQUIRE, 2, ticket.key, ticket.base_key,
                                                    ticket.owner, ticket.observation, ticket.base_digest)
        if status != 'ok':
            diagnostic['reason'] = status
            return None
        previous = json.loads(rows[0] or '{}')
        ticket.select(previous, points, diagnostic)
        ticket.select_base(previous, points, rows[1], diagnostic, sectioned)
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
