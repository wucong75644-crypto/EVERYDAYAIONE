"""One debit per desktop inference; no provider I/O inside database transactions."""
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.db_scope import DatabaseAccessKind as Kind, DatabaseScope, _scoped_cursor
from services.desktop_inference import InferenceError, Principal

from services.desktop_video_price import VERSION as VIDEO_VERSION

METRICS = frozenset(('videos', 'images', 'prompt_tokens', 'completion_tokens', 'total_tokens',
                     'input_tokens', 'output_tokens'))


class DesktopLedger:
    def __init__(self, pool, *, price_version):
        if not price_version:
            raise ValueError('Missing price version')
        self.pool = pool
        self.price_version = price_version

    def _cursor(self, actor, kind=Kind.RUNTIME):
        return _scoped_cursor(self.pool, DatabaseScope(
            actor.user_id, actor.org_id, kind, actor.request_id))

    @staticmethod
    def _member(cur, actor, admin=False):
        cur.execute("""SELECT m.role FROM org_members m JOIN users u ON u.id=m.user_id
                    JOIN organizations o ON o.id=m.org_id
                    WHERE m.org_id=%s AND m.user_id=%s AND m.status='active'
                    AND u.status='active' AND o.status='active'
                    FOR SHARE OF m,o FOR UPDATE OF u""", (actor.org_id, actor.user_id))
        member = cur.fetchone()
        if not member or (admin and member['role'] not in ('owner', 'admin')):
            raise InferenceError(403, 'org_forbidden', '企业权限不足')

    def lookup(self, actor, route, key_hash):
        """Recover the original receipt without re-posting a paid request."""
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""SELECT id AS request_id,phase,actual,usage FROM desktop_inference
                        WHERE org_id=%s AND user_id=%s AND route=%s AND key_hash=%s""",
                        (actor.org_id, actor.user_id, route, key_hash))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到请求')
            return row

    def reserve(self, actor, route, key, digest, alias, model_id, maximum, task_id):
        if type(maximum) is not int or not 0 < maximum <= 2147483647:
            raise InferenceError(400, 'unsupported_capability', '缺少可验证的价格上限')
        tx = uuid4()
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            identity = (actor.org_id, actor.user_id, route, key)
            cur.execute("""INSERT INTO desktop_inference
                (org_id,user_id,route,key_hash,id,payload_hash,task_hash,alias,model_id,
                 price_version,maximum,tx_id,phase)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved')
                ON CONFLICT (org_id,user_id,route,key_hash) DO NOTHING RETURNING id""",
                        (*identity, actor.request_id, digest, task_id, alias, model_id,
                         VIDEO_VERSION if '/videos/' in route else self.price_version, maximum, tx))
            if not cur.fetchone():
                cur.execute("""SELECT id,payload_hash,actual FROM desktop_inference
                    WHERE org_id=%s AND user_id=%s AND route=%s AND key_hash=%s""", identity)
                old = cur.fetchone()
                code = ('idempotency_conflict' if digest != old['payload_hash'] else
                        'request_in_progress' if old['actual'] is None else 'request_already_completed')
                raise InferenceError(409, code, '请核对原请求', request_id=str(old['id']))
            cur.execute("""UPDATE users SET credits=credits-%s,updated_at=now()
                         WHERE id=%s AND credits>=%s RETURNING credits""",
                        (maximum, actor.user_id, maximum))
            if not cur.fetchone():
                raise InferenceError(402, 'insufficient_credits', '当前积分不足')
            # NULL excludes pending operations from cleanup_expired_credit_locks().
            cur.execute("""INSERT INTO credit_transactions
                (id,task_id,user_id,org_id,amount,type,status,reason,expires_at)
                VALUES (%s,%s,%s,%s,%s,'lock','pending','Desktop inference',NULL)""",
                        (tx, actor.request_id, actor.user_id, actor.org_id, maximum))

    @staticmethod
    def _row(cur, actor):
        cur.execute("""SELECT * FROM desktop_inference WHERE id=%s
                    AND org_id=%s AND user_id=%s FOR UPDATE""",
                    (actor.request_id, actor.org_id, actor.user_id))
        row = cur.fetchone()
        if not row:
            raise InferenceError(403, 'org_forbidden', '无权访问此交易')
        return row

    def dispatch(self, actor):
        try:
            with self._cursor(actor) as cur:
                self._member(cur, actor)
                row = self._row(cur, actor)
                if row['phase'] != 'reserved':
                    raise InferenceError(409, 'request_in_progress', '禁止重复提交')
                cur.execute("""UPDATE desktop_inference SET phase='submitting',updated_at=now()
                               WHERE id=%s""", (actor.request_id,))
        except InferenceError as exc:
            if exc.status == 403:
                self.release_unsubmitted(actor)
            raise

    def accepted(self, actor, provider_id):
        if not isinstance(provider_id, str) or not 0 < len(provider_id) <= 256:
            raise ValueError('Invalid provider receipt')
        with self._cursor(actor) as cur:
            row = self._row(cur, actor)
            if row['phase'] not in ('submitting', 'unknown') or row['provider_id']:
                raise ValueError('Receipt cannot be reassigned')
            cur.execute("""UPDATE desktop_inference SET phase='accepted',
                        provider_id=%s,updated_at=now() WHERE id=%s""", (provider_id, actor.request_id))

    def uncertain(self, actor):
        with self._cursor(actor) as cur:
            row = self._row(cur, actor)
            if row['phase'] in ('accepted', 'submitting'):
                cur.execute("UPDATE desktop_inference SET phase='unknown',updated_at=now() WHERE id=%s",
                            (actor.request_id,))

    def finish(self, actor, actual, usage):
        return self._settle(actor, actual, usage, 'confirmed')

    def failed(self, actor):
        return self._settle(actor, 0, {}, 'refunded')

    def release_unsubmitted(self, actor):
        return self._settle(actor, 0, {}, 'refunded', reserved_only=True)

    def _settle(self, actor, actual, usage, phase, *, reserved_only=False):
        if not isinstance(usage, dict) or not usage.keys() <= METRICS or any(
                type(v) is not int or v < 0 for v in usage.values()):
            raise ValueError('Invalid usage')
        with self._cursor(actor) as cur:
            # Keep lock order consistent with dispatch even for disabled employees.
            cur.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (actor.user_id,))
            row = self._row(cur, actor)
            if row['actual'] is not None or (reserved_only and row['phase'] != 'reserved'):
                return False
            if phase == 'confirmed' and row['phase'] == 'reserved':
                raise ValueError('No dispatch evidence')
            if type(actual) is not int or not 0 <= actual <= row['maximum']:
                raise ValueError('Usage outside approved bounds; reconcile original transaction')
            cur.execute("""UPDATE credit_transactions SET status=%s,confirmed_at=now(),
                        amount=CASE WHEN %s>0 THEN %s ELSE amount END
                        WHERE id=%s AND task_id=%s AND user_id=%s AND org_id=%s
                        AND status='pending' AND amount=%s RETURNING id""",
                        (phase if actual else 'refunded', actual, actual, row['tx_id'],
                         actor.request_id, actor.user_id, actor.org_id, row['maximum']))
            if not cur.fetchone():
                raise RuntimeError('Original reservation missing or inconsistent')
            cur.execute("""UPDATE users SET credits=credits+%s,updated_at=now()
                         WHERE id=%s RETURNING credits""", (row['maximum'] - actual, actor.user_id))
            balance = cur.fetchone()['credits']
            # History is net realized spend. Holds/releases are in credit_transactions.
            if actual:
                kind = 'image_generation_cost' if '/images/' in row['route'] else 'conversation_cost'
                if '/videos/' in row['route']:
                    kind = 'video_generation_cost'
                cur.execute("""INSERT INTO credits_history
                    (user_id,org_id,change_amount,balance_after,change_type,description,related_id)
                    VALUES (%s,%s,%s,%s,%s::credits_change_type,'Desktop inference',%s)""",
                            (actor.user_id, actor.org_id, -actual, balance, kind, actor.request_id))
            cur.execute("""UPDATE desktop_inference SET phase=%s,actual=%s,usage=%s,updated_at=now()
                        WHERE id=%s""", (phase, actual, Jsonb(usage), actor.request_id))
            return True

    def usage(self, actor, since, until):
        with self._cursor(actor, Kind.RUNTIME_ADMIN) as cur:
            self._member(cur, actor, admin=True)
            cur.execute("""SELECT user_id,alias,model_id,phase,count(*) requests,
                        sum(actual) credits, sum((usage->>'total_tokens')::bigint) tokens,
                        sum((usage->>'images')::bigint) images, sum((usage->>'videos')::bigint) videos
                        FROM desktop_inference WHERE org_id=%s AND created_at>=%s AND created_at<%s
                        GROUP BY user_id,alias,model_id,phase ORDER BY user_id,alias,model_id,phase""",
                        (actor.org_id, since, until))
            return cur.fetchall()

    def pending(self, seconds, limit=100):
        if seconds < 0 or not 1 <= limit <= 500:
            raise ValueError('Invalid reconciliation window')
        with _scoped_cursor(self.pool, DatabaseScope(None, None, Kind.WORKER)) as cur:
            cur.execute("""SELECT id,user_id,org_id,phase,model_id,provider_id,maximum,route
                        FROM desktop_inference WHERE actual IS NULL
                        AND updated_at < now()-make_interval(secs=>%s)
                        ORDER BY updated_at,id LIMIT %s""", (seconds, limit))
            return [(Principal(str(r['org_id']), str(r['user_id']), str(r['id'])), r)
                    for r in cur.fetchall()]

    def status(self, actor, request_id):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""SELECT phase,actual,usage FROM desktop_inference
                        WHERE id=%s AND org_id=%s AND user_id=%s""",
                        (request_id, actor.org_id, actor.user_id))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到请求')
            return row

    def image_result(self, actor, request_id):
        """Scope original media to its employee. No locks are held during supplier I/O."""
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""SELECT route,alias,model_id,provider_id,phase,created_at
                        FROM desktop_inference WHERE id=%s AND org_id=%s AND user_id=%s
                        AND route IN ('/api/v1/images/generations','/api/v1/images/edits')""",
                        (request_id, actor.org_id, actor.user_id))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到图片请求')
            return row

    def image_operation(self, provider_id):
        with _scoped_cursor(self.pool, DatabaseScope(None, None, Kind.WORKER)) as cur:
            cur.execute("""SELECT id,user_id,org_id,model_id,maximum FROM desktop_inference
                        WHERE provider_id=%s AND route LIKE '/api/v1/images/%%'
                        AND actual IS NULL""", (provider_id,))
            row = cur.fetchone()
            if row:
                return Principal(str(row['org_id']), str(row['user_id']), str(row['id'])), row
            return None

    def defer(self, actor):
        with self._cursor(actor) as cur:
            cur.execute("""UPDATE desktop_inference SET updated_at=now()
                        WHERE id=%s AND org_id=%s AND user_id=%s AND actual IS NULL""",
                        (actor.request_id, actor.org_id, actor.user_id))

    def video_operation(self, actor, request_id):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""SELECT phase,actual,maximum,model_id,provider_id FROM desktop_inference
                        WHERE id=%s AND org_id=%s AND user_id=%s
                        AND route='/api/v1/videos/generations'""",
                        (request_id, actor.org_id, actor.user_id))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到视频请求')
            return row
