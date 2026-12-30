"""Desktop authorization. Use persistent sessions for server assembly.

Redis holds temporary challenges. PostgreSQL records revocation and rotation.
Membership checks always consult the current account and organization.
"""
import base64
import hashlib
import json
import re
import secrets
import time
from collections.abc import Callable
from contextlib import contextmanager

from core.db_scope import DatabaseScope, DatabaseAccessKind, _scoped_cursor
from redis import Redis
from redis.exceptions import WatchError


# Redis 6.2 lacks PEXPIRE LT. Recheck the deadline at EXEC, so an attempt
# nearing its expiry can never gain time between the WATCH read and the write.
_CAP_GRANT_TTL = """
if redis.call('PTTL', KEYS[1]) > tonumber(ARGV[1]) then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
"""


class Denied(Exception):
    """An invalid, expired or racing grant. Never echo input values."""


class AccessExpired(Denied):
    pass


class Forbidden(Denied):
    pass


def _require(ok):
    if not ok:
        raise Denied()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _secret():
    return secrets.token_urlsafe(32)


def _key(kind, identifier):
    _require(re.fullmatch(r'[A-Za-z0-9_-]{43}', identifier))
    return f'xl:desktop:{kind}:{identifier}'


def _check_secret(value, expected):
    _require(secrets.compare_digest(_digest(value), expected))


class DesktopSessions:
    CLIENT = 'everydayai-desktop'
    ATTEMPT_SECONDS = 300
    GRANT_SECONDS = 60

    def __init__(self, redis: Redis, check_member: Callable[[str, str], bool],
                 *, enabled_orgs=frozenset(), access_seconds: int, family_seconds: int):
        if not 0 < access_seconds <= family_seconds:
            raise ValueError('Invalid desktop session lifetime')
        self.redis = redis
        self.check_member = check_member
        self.enabled_orgs = frozenset(enabled_orgs)
        self.access_seconds = access_seconds
        self.family_seconds = family_seconds

    def _authorize(self, record):
        if (record['org_id'] not in self.enabled_orgs or
                self.check_member(record['org_id'], record['user_id']) is not True):
            raise Forbidden()

    @contextmanager
    def _watch(self, key):
        # A losing request must never retry a consumed grant or refresh token.
        try:
            with self.redis.pipeline() as pipe:
                pipe.watch(key)
                raw = pipe.get(key)
                _require(raw)
                yield pipe, json.loads(raw)
                pipe.execute()
        except WatchError:
            raise Denied() from None

    def start(self, *, client_id, platform, org_id, method, client_state,
              code_challenge, code_challenge_method, redirect_uri=None):
        _require(client_id == self.CLIENT and platform in ('macos', 'windows', 'linux'))
        _require(org_id in self.enabled_orgs and 16 <= len(client_state) <= 256)
        _require(method in ('wecom_qr', 'wecom_browser', 'sms', 'password'))
        _require(code_challenge_method == 'S256')
        _require(re.fullmatch(r'[A-Za-z0-9_-]{43}', code_challenge))
        if method == 'wecom_browser':
            match = re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})/oauth/callback', redirect_uri or '')
            _require(match and int(match[1]) <= 65535)
        else:
            _require(redirect_uri is None)
        aid, secret = _secret(), _secret()
        record = dict(method=method, state=client_state, org_id=org_id, client_id=client_id,
                      challenge=code_challenge, redirect=redirect_uri, owner=_digest(secret),
                      phase='pending')
        _require(self.redis.set(_key('attempt', aid), json.dumps(record),
                                ex=self.ATTEMPT_SECONDS, nx=True))
        return dict(attempt_id=aid, attempt_secret=secret, expires_in=self.ATTEMPT_SECONDS)

    def pending_org(self, attempt_id, attempt_secret, method):
        raw = self.redis.get(_key('attempt', attempt_id))
        _require(raw)
        record = json.loads(raw)
        _check_secret(attempt_secret, record['owner'])
        _require(record['phase'] == 'pending' and record['method'] == method)
        _require(record['org_id'] in self.enabled_orgs)
        return record['org_id']

    def check_pending(self, attempt_id, method, org_id):
        """Internal, after consuming an independent provider ticket."""
        raw = self.redis.get(_key('attempt', attempt_id))
        _require(raw)
        record = json.loads(raw)
        _require(record['phase'] == 'pending' and record['method'] == method)
        _require(record['org_id'] == org_id and org_id in self.enabled_orgs)

    def verified(self, attempt_id, *, method, org_id, user_id):
        """Internal only. Identity must come from a verified provider or account service."""
        key = _key('attempt', attempt_id)
        with self._watch(key) as (pipe, row):
            _require(row['phase'] == 'pending' and row['method'] == method)
            _require(row['org_id'] == org_id)
            row.update(user_id=user_id, phase='verified')
            self._authorize(row)
            pipe.multi()
            pipe.set(key, json.dumps(row), keepttl=True)

    def result(self, attempt_id, attempt_secret):
        key = _key('attempt', attempt_id)
        with self._watch(key) as (pipe, row):
            _check_secret(attempt_secret, row['owner'])
            _require(row['method'] != 'wecom_browser')
            if row['phase'] == 'pending':
                pipe.multi()
                pipe.exists(key)
                return {'status': 'pending'}
            return self._grant(pipe, key, attempt_id, row)

    def browser_grant(self, attempt_id):
        """Trusted callback only, always deliver to the stored loopback address."""
        key = _key('attempt', attempt_id)
        with self._watch(key) as (pipe, row):
            _require(row['method'] == 'wecom_browser')
            return row['redirect'], self._grant(pipe, key, attempt_id, row)

    def _grant(self, pipe, key, aid, row):
        _require(row['phase'] == 'verified')
        self._authorize(row)
        code = aid + '.' + _secret()
        row.update(phase='issued', grant=_digest(code))
        remaining = pipe.pttl(key)
        _require(remaining > 0)
        pipe.multi()
        pipe.set(key, json.dumps(row), keepttl=True)
        if remaining > self.GRANT_SECONDS * 1000:
            pipe.eval(_CAP_GRANT_TTL, 1, key, self.GRANT_SECONDS * 1000)
        return dict(status='ready', code=code, state=row['state'])

    def cancel(self, attempt_id, attempt_secret):
        key = _key('attempt', attempt_id)
        with self._watch(key) as (pipe, row):
            _check_secret(attempt_secret, row['owner'])
            pipe.multi()
            pipe.delete(key)

    def _exchange(self, *, code, client_id, code_verifier, attempt_id=None, redirect_uri=None):
        aid = code.partition('.')[0]
        key = _key('attempt', aid)
        with self._watch(key) as (pipe, row):
            _require(row['phase'] == 'issued' and client_id == row['client_id'])
            _check_secret(code, row['grant'])
            _require(redirect_uri == row['redirect'])
            _require(attempt_id == (None if redirect_uri else aid))
            _require(re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', code_verifier))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
            _require(secrets.compare_digest(challenge.rstrip(b'=').decode(), row['challenge']))
            self._authorize(row)
            sid = _secret()
            session = dict(org_id=row['org_id'], user_id=row['user_id'], session_id=sid,
                           expires=time.time() + self.family_seconds)
            tokens = self._rotate(session)
            pipe.multi()
            pipe.delete(key)
            self._stage_session(pipe, session)
        return tokens, session

    def _stage_session(self, pipe, session):
        pipe.set(_key('session', session['session_id']), json.dumps(session), ex=self.family_seconds)

    def exchange(self, **kwargs):
        return self._exchange(**kwargs)[0]

    def _rotate(self, session):
        sid = session['session_id']
        access, refresh = 'xa.' + sid + '.' + _secret(), 'xr.' + sid + '.' + _secret()
        now = time.time()
        ttl = min(self.access_seconds, int(session['expires'] - now))
        _require(ttl > 0)
        session.update(access=_digest(access), refresh=_digest(refresh), until=now + ttl)
        return dict(access_token=access, refresh_token=refresh, expires_in=ttl,
                    token_type='Bearer', session_id=sid, org_id=session['org_id'],
                    user_id=session['user_id'])

    @staticmethod
    def _session_key(token, kind):
        prefix, _, tail = token.partition('.')
        sid, _, secret = tail.partition('.')
        _require(prefix == kind and re.fullmatch(r'[A-Za-z0-9_-]{43}', secret))
        return _key('session', sid)

    def refresh(self, refresh_token):
        key = self._session_key(refresh_token, 'xr')
        spent = key + ':spent:' + _digest(refresh_token)
        tokens = None
        with self._watch(key) as (pipe, row):
            if secrets.compare_digest(_digest(refresh_token), row['refresh']):
                self._authorize(row)
                old_access = row["access"]
                tokens = self._rotate(row)
                pipe.multi()
                pipe.set(spent, old_access, exat=int(row['expires']) + 1)
                pipe.set(key, json.dumps(row), keepttl=True)
            else:
                # Only a known spent token may revoke the family.
                _require(pipe.exists(spent))
                pipe.multi()
                pipe.delete(key)
        if tokens is None:
            raise Denied()
        return tokens

    def access(self, access_token, org_id):
        sid = self._session_key(access_token, 'xa').rsplit(':', 1)[1]
        return self.websocket_user(sid, _digest(access_token), org_id)

    def websocket_user(self, sid, access_hash, org_id):
        # Only internal, single-use ticket context can supply the binding.
        key = _key('session', sid)
        raw = self.redis.get(key)
        _require(raw)
        row = json.loads(raw)
        _require(secrets.compare_digest(access_hash, row['access']))
        if row['org_id'] != org_id:
            raise Forbidden()
        if time.time() >= row['until']:
            raise AccessExpired()
        self._authorize(row)
        _require(self.redis.get(key) == raw)
        return row['user_id']

    def logout(self, access_token, refresh_token, org_id):
        key = self._session_key(access_token, 'xa')
        _require(key == self._session_key(refresh_token, 'xr'))
        # Rotation and logout serialize on the same key. A matching previously
        # rotated pair may revoke its own family, but never authenticate again.
        spent = key + ':spent:' + _digest(refresh_token)
        revoked = self.redis.eval("""
            local raw = redis.call('GET', KEYS[1])
            if not raw then return 0 end
            local row = cjson.decode(raw)
            if row.org_id ~= ARGV[1] then return 0 end
            local current = row.access == ARGV[2] and row.refresh == ARGV[3]
            if current or redis.call('GET', KEYS[2]) == ARGV[2] then
                return redis.call('DEL', KEYS[1])
            end
            return 0
        """, 2, key, spent, org_id, _digest(access_token), _digest(refresh_token))
        _require(revoked)


class PersistentDesktopSessions(DesktopSessions):
    """Store only temporary grants in Redis. Durable authority and token hashes live in PG."""

    def __init__(self, redis, check_member, *, db, **kwargs):
        super().__init__(redis, check_member, **kwargs)
        self.pool = db.pool

    def _cursor(self):
        return _scoped_cursor(self.pool, DatabaseScope(None, None, DatabaseAccessKind.AUTHORIZATION))

    def expired_counts(self):
        """Operator-only aggregate, no token material and no changes to retained evidence."""
        with self._cursor() as cur:
            cur.execute("""
                SELECT
                    (SELECT count(*) FROM desktop_attempts a
                     WHERE a.expires_at <= now()
                       AND NOT EXISTS (SELECT 1 FROM desktop_sessions s
                                       WHERE s.attempt_hash = a.attempt_hash)) AS unused_attempts,
                    (SELECT count(*) FROM desktop_sessions
                     WHERE expires_at <= now()) AS sessions,
                    (SELECT count(*) FROM desktop_spent_refresh r
                     JOIN desktop_sessions s USING (session_id)
                     WHERE s.expires_at <= now()) AS spent_pairs
            """)
            return cur.fetchone()

    def start(self, **params):
        result = super().start(**params)
        with self._cursor() as cur:
            cur.execute("""INSERT INTO desktop_attempts(attempt_hash,org_id,expires_at,owner_hash)
                           VALUES (%s,%s,clock_timestamp()+%s*interval '1 second',%s)""",
                        (_digest(result['attempt_id']), params['org_id'], self.ATTEMPT_SECONDS,
                         _digest(result['attempt_secret'])))
        return result

    def result(self, attempt_id, attempt_secret):
        # Only the original Gateway may distinguish terminal states.
        _key('attempt', attempt_id)
        with self._cursor() as cur:
            cur.execute("""SELECT a.owner_hash, a.terminal_at,
                           a.expires_at<=clock_timestamp() AS expired, s.session_id
                           FROM desktop_attempts a LEFT JOIN desktop_sessions s
                             ON s.attempt_hash=a.attempt_hash
                           WHERE a.attempt_hash=%s FOR UPDATE OF a""", (_digest(attempt_id),))
            row = cur.fetchone()
            _require(row and row['owner_hash'] and not row['session_id'])
            _check_secret(attempt_secret, row['owner_hash'])
            if row['terminal_at']:
                return {'status': 'cancelled'}
            if row['expired']:
                return {'status': 'expired'}
        # Member authorization may borrow another connection. Exchange still
        # locks and consumes the durable attempt before issuing credentials.
        return super().result(attempt_id, attempt_secret)

    def pending_org(self, attempt_id, attempt_secret, method):
        org = super().pending_org(attempt_id, attempt_secret, method)
        self.check_pending(attempt_id, method, org)
        return org

    def check_pending(self, attempt_id, method, org_id):
        super().check_pending(attempt_id, method, org_id)
        with self._cursor() as cur:
            cur.execute("""SELECT 1 FROM desktop_attempts WHERE attempt_hash=%s AND org_id=%s
                           AND terminal_at IS NULL AND expires_at>clock_timestamp()""",
                        (_digest(attempt_id), org_id))
            _require(cur.fetchone())

    def cancel(self, attempt_id, attempt_secret):
        raw = self.redis.get(_key('attempt', attempt_id))
        _require(raw)
        _check_secret(attempt_secret, json.loads(raw)['owner'])
        with self._cursor() as cur:
            cur.execute("""UPDATE desktop_attempts SET terminal_at=clock_timestamp()
                           WHERE attempt_hash=%s AND terminal_at IS NULL""", (_digest(attempt_id),))
            _require(cur.rowcount)
        self.redis.delete(_key('attempt', attempt_id))

    def _stage_session(self, pipe, session):
        # The Redis transaction only consumes the grant. A failed PG write forces re-login.
        pass

    @staticmethod
    def _member(cur, row):
        cur.execute("""SELECT 1 FROM users u JOIN org_members m ON u.id=m.user_id
                       JOIN organizations o ON o.id=m.org_id
                       WHERE u.id=%s AND o.id=%s AND u.status='active'
                       AND m.status='active' AND o.status='active' FOR SHARE OF u,m,o""",
                    (row['user_id'], row['org_id']))
        if not cur.fetchone():
            raise Forbidden()

    def exchange(self, **params):
        tokens, row = self._exchange(**params)
        attempt = _digest(params['code'].partition('.')[0])
        with self._cursor() as cur:
            cur.execute("""UPDATE desktop_attempts SET terminal_at=clock_timestamp()
                           WHERE attempt_hash=%s AND org_id=%s AND terminal_at IS NULL
                           AND expires_at>clock_timestamp()""", (attempt, row['org_id']))
            _require(cur.rowcount)
            self._member(cur, row)
            cur.execute("""INSERT INTO desktop_sessions
                        (session_id,attempt_hash,org_id,user_id,access_hash,refresh_hash,access_until,expires_at)
                        VALUES (%s,%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s))""",
                        (row['session_id'], attempt, row['org_id'], row['user_id'],
                         row['access'], row['refresh'], row['until'], row['expires']))
        return tokens

    def _load(self, cur, token, prefix):
        sid = self._session_key(token, prefix).rsplit(':', 1)[1]
        return self._load_sid(cur, sid)

    @staticmethod
    def _load_sid(cur, sid):
        cur.execute("""SELECT session_id,org_id::text,user_id::text,access_hash,refresh_hash,
                       extract(epoch from expires_at)::double precision AS expires,
                       access_until <= clock_timestamp() AS expired
                       FROM desktop_sessions WHERE session_id=%s AND revoked_at IS NULL
                       AND expires_at>clock_timestamp() FOR UPDATE""", (sid,))
        row = cur.fetchone()
        _require(row)
        return row

    def access(self, access_token, org_id):
        sid = self._session_key(access_token, 'xa').rsplit(':', 1)[1]
        return self.websocket_user(sid, _digest(access_token), org_id)

    def websocket_user(self, sid, access_hash, org_id):
        with self._cursor() as cur:
            row = self._load_sid(cur, sid)
            _require(secrets.compare_digest(access_hash, row['access_hash']))
            if row['org_id'] != org_id or org_id not in self.enabled_orgs:
                raise Forbidden()
            if row['expired']:
                raise AccessExpired()
            self._member(cur, row)
        self._authorize(row)
        return row['user_id']

    @staticmethod
    def _revoke(cur, sid):
        cur.execute("UPDATE desktop_sessions SET revoked_at=clock_timestamp() WHERE session_id=%s", (sid,))

    def refresh(self, refresh_token):
        # Do not hold a pool connection while the external membership check borrows one.
        with self._cursor() as cur:
            snapshot = self._load(cur, refresh_token, 'xr')
        if secrets.compare_digest(_digest(refresh_token), snapshot['refresh_hash']):
            self._authorize(snapshot)
        tokens = None
        with self._cursor() as cur:
            row = self._load(cur, refresh_token, 'xr')
            sid = row['session_id']
            if secrets.compare_digest(_digest(refresh_token), row['refresh_hash']):
                _require(snapshot['refresh_hash'] == row['refresh_hash'])
                self._member(cur, row)
                tokens = self._rotate(row)
                cur.execute("INSERT INTO desktop_spent_refresh(session_id,refresh_hash,access_hash) VALUES (%s,%s,%s)",
                            (sid, row['refresh_hash'], row['access_hash']))
                cur.execute("""UPDATE desktop_sessions SET access_hash=%s,refresh_hash=%s,
                               access_until=to_timestamp(%s) WHERE session_id=%s""",
                            (row['access'], row['refresh'], row['until'], sid))
            else:
                cur.execute("SELECT 1 FROM desktop_spent_refresh WHERE session_id=%s AND refresh_hash=%s",
                            (sid, _digest(refresh_token)))
                _require(cur.fetchone())
                self._revoke(cur, sid)
        _require(tokens)
        return tokens

    def logout(self, access_token, refresh_token, org_id):
        _require(self._session_key(access_token, 'xa') == self._session_key(refresh_token, 'xr'))
        with self._cursor() as cur:
            row = self._load(cur, access_token, 'xa')
            _require(row['org_id'] == org_id)
            pair = (_digest(refresh_token), _digest(access_token))
            if pair != (row['refresh_hash'], row['access_hash']):
                cur.execute("""SELECT 1 FROM desktop_spent_refresh WHERE session_id=%s
                               AND refresh_hash=%s AND access_hash=%s""", (row['session_id'], *pair))
                _require(cur.fetchone())
            self._revoke(cur, row['session_id'])
