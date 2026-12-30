"""Temporary resource leases for original downloads, independent of task slots."""
from hashlib import sha256

CLAIM_PATH = '/api/v1/images/{request_id}'
CLAIM_RATE = 30
CLAIM_IP_RATE = 180
CLAIM_PARALLEL = 2
GLOBAL_PARALLEL = 4

# Use Redis time across workers. A dead worker cannot strand its lease.
_ACQUIRE = """
local t = redis.call('TIME')
local ms = tonumber(t[1])*1000 + math.floor(tonumber(t[2])/1000)
for i,k in ipairs(KEYS) do
    redis.call('ZREMRANGEBYSCORE', k, '-inf', ms)
    if redis.call('ZCARD', k) >= tonumber(ARGV[i]) then return i end
end
for _,k in ipairs(KEYS) do
    redis.call('ZADD', k, ms+tonumber(ARGV[4]), ARGV[3])
    redis.call('PEXPIRE', k, ARGV[4])
end
return 0
"""
_RELEASE = """
for _,k in ipairs(KEYS) do redis.call('ZREM', k, ARGV[1]) end
return 1
"""


class ClaimLease:
    def __init__(self, redis, actor, timeout):
        self.redis = redis
        self.token = actor.request_id
        self.ttl = (int(timeout) + 60) * 1000
        employee = sha256(str(actor.user_id).encode()).hexdigest()
        self.keys = ('xl:claim:user:' + employee, 'xl:claim:global')

    def acquire(self):
        return self.redis.eval(_ACQUIRE, 2, *self.keys, CLAIM_PARALLEL, GLOBAL_PARALLEL,
                               self.token, self.ttl)

    def release(self):
        self.redis.eval(_RELEASE, 2, *self.keys, self.token)
