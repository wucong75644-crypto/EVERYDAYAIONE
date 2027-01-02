"""One debit per desktop inference; no provider I/O inside database transactions."""
from uuid import uuid4

from psycopg.errors import InsufficientPrivilege, UndefinedColumn, UndefinedTable
from psycopg.types.json import Jsonb

from core.config import settings
from core.db_scope import DatabaseAccessKind as Kind, DatabaseScope, _scoped_cursor
from services.desktop_bailian_rates import cost_units, fully_priced
from services.desktop_catalog import DESKTOP_CHAT_IDS
from services.desktop_chat import bailian_credits
from services.desktop_image_events import image_statuses, publish_image, recover_images
from services.desktop_inference import InferenceError, Principal
from services.desktop_kie_models import KIE_CHATS, valid_cost
from services.desktop_video_price import VERSION as VIDEO_VERSION
from services.desktop_receipt_usage import METRICS, organization_usage, public_usage

_MICROS = 1_000_000
_BAILIAN_VERSION = 'xl-bailian-cache-v1'
_KIE_HOLD = 'Desktop KIE chat hold v1 1h'
_CHAT = '/api/v1/chat/completions'


def _prepare_carry(cur, actor):
    """Reserve only after the fractional account exists and is writable under RLS."""
    try:
        cur.execute("""INSERT INTO public.desktop_kie_carry (org_id,user_id) VALUES (%s,%s)
                    ON CONFLICT (org_id,user_id) DO NOTHING""", (actor.org_id, actor.user_id))
        cur.execute("""SELECT carry_micros FROM public.desktop_kie_carry
                    WHERE org_id=%s AND user_id=%s FOR UPDATE""", (actor.org_id, actor.user_id))
        if not cur.fetchone():
            raise InferenceError(503, 'service_unavailable', '计费服务暂不可用')
    except (UndefinedTable, UndefinedColumn, InsufficientPrivilege):
        raise InferenceError(503, 'service_unavailable', '计费服务暂不可用') from None


def _apply_carry(cur, actor, cost, maximum, usage, provider):
    """Called only after locking the wallet and an unsettled order, in that order."""
    if not valid_cost(cost, maximum):
        raise ValueError('Invalid chat cost')
    micros = int(cost * _MICROS)
    cur.execute("""SELECT carry_micros FROM public.desktop_kie_carry
                WHERE org_id=%s AND user_id=%s FOR UPDATE""", (actor.org_id, actor.user_id))
    account = cur.fetchone()
    if not account:
        raise RuntimeError('Missing fractional account')
    debit, carry = divmod(account['carry_micros'] + micros, _MICROS)
    cur.execute("""UPDATE public.desktop_kie_carry SET carry_micros=%s
                WHERE org_id=%s AND user_id=%s RETURNING carry_micros""",
                (carry, actor.org_id, actor.user_id))
    if not cur.fetchone():
        raise RuntimeError('Chat carry update failed')
    return debit, {**usage, f'{provider}_cost_micros': micros, f'{provider}_carry_micros': carry}


def _public(row):
    if 'usage' in row:
        row['usage'] = public_usage(row['usage'])
    if row.pop('image_async') and row['actual'] is None:
        row['phase'] = 'queued' if row['phase'] == 'reserved' else 'running'
    return row


def _receipt(row):
    return _public(dict(request_id=str(row['id']), image_async=True,
                        phase=row['phase'], actual=row['actual']))


class DesktopLedger:
    def __init__(self, pool, *, price_version, redis=None, archive_outputs=False):
        self.redis = redis
        if not price_version:
            raise ValueError('Missing price version')
        self.pool = pool
        self.archive_outputs = archive_outputs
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
            cur.execute("""SELECT id AS request_id,phase,actual,usage,image_async FROM desktop_inference
                        WHERE org_id=%s AND user_id=%s AND route=%s AND key_hash=%s""",
                        (actor.org_id, actor.user_id, route, key_hash))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到请求')
            return _public(row)

    def image_statuses(self, actor, request_ids):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            return image_statuses(cur, actor, request_ids)

    def recover_images(self, actor):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            return recover_images(cur, actor)

    def mark_image_delivered(self, actor, original_id):
        """First completed ASGI response, not a client-side disk acknowledgement."""
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""UPDATE desktop_inference SET image_delivered_at=clock_timestamp()
                        WHERE org_id=%s AND user_id=%s AND id=%s AND image_async
                        AND phase='confirmed' AND image_delivered_at IS NULL""",
                        (actor.org_id, actor.user_id, original_id))

    def enqueue_image(self, actor, route, key, digest, alias, model_id, maximum, task_id, payload):
        if route not in ('/api/v1/images/generations', '/api/v1/images/edits') or not isinstance(payload, dict):
            raise ValueError('Invalid image order')
        return self.reserve(actor, route, key, digest, alias, model_id, maximum, task_id, image=payload)

    def reserve(self, actor, route, key, digest, alias, model_id, maximum, task_id, *, image=None):
        if type(maximum) is not int or not 0 < maximum <= 2147483647:
            raise InferenceError(400, 'unsupported_capability', '缺少可验证的价格上限')
        tx = uuid4()
        bailian = route == _CHAT and model_id in DESKTOP_CHAT_IDS
        version = VIDEO_VERSION if '/videos/' in route else self.price_version
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            identity = (actor.org_id, actor.user_id, route, key)
            cur.execute("""INSERT INTO desktop_inference
                (org_id,user_id,route,key_hash,id,payload_hash,task_hash,alias,model_id,
                 price_version,maximum,tx_id,phase,image_async,image_input,image_due)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved',%s,%s,
                    CASE WHEN %s THEN clock_timestamp() END)
                ON CONFLICT (org_id,user_id,route,key_hash) DO NOTHING RETURNING id""",
                        (*identity, actor.request_id, digest, task_id, alias, model_id,
                         _BAILIAN_VERSION if bailian else version, maximum, tx,
                         image is not None, Jsonb(image) if image is not None else None, image is not None))
            if not cur.fetchone():
                cur.execute("""SELECT id,payload_hash,actual,phase,image_async FROM desktop_inference
                    WHERE org_id=%s AND user_id=%s AND route=%s AND key_hash=%s""", identity)
                old = cur.fetchone()
                if image is not None and old['image_async'] and digest == old['payload_hash']:
                    return _receipt(old)
                code = ('idempotency_conflict' if digest != old['payload_hash'] else
                        'request_in_progress' if old['actual'] is None else 'request_already_completed')
                raise InferenceError(409, code, '请核对原请求', request_id=str(old['id']))
            kie_chat = route == _CHAT and model_id in KIE_CHATS
            if kie_chat or bailian:
                _prepare_carry(cur, actor)
            cur.execute("""UPDATE users SET credits=credits-%s,updated_at=now()
                         WHERE id=%s AND credits>=%s RETURNING credits""",
                        (maximum, actor.user_id, maximum))
            if not cur.fetchone():
                raise InferenceError(402, 'insufficient_credits', '当前积分不足')
            # NULL excludes pending operations from cleanup_expired_credit_locks().
            cur.execute("""INSERT INTO credit_transactions
                (id,task_id,user_id,org_id,amount,type,status,reason,expires_at)
                VALUES (%s,%s,%s,%s,%s,'lock','pending',%s,NULL)""",
                        (tx, actor.request_id, actor.user_id, actor.org_id, maximum,
                         _KIE_HOLD if kie_chat else 'Desktop inference'))
        if image is not None:
            publish_image(self.redis, actor)
            return dict(request_id=str(actor.request_id), phase='queued', actual=None)

    @staticmethod
    def _row(cur, actor):
        cur.execute("""SELECT * FROM desktop_inference WHERE id=%s
                    AND org_id=%s AND user_id=%s FOR UPDATE""",
                    (actor.request_id, actor.org_id, actor.user_id))
        row = cur.fetchone()
        if not row:
            raise InferenceError(403, 'org_forbidden', '无权访问此交易')
        return row

    def renew_image_claim(self, actor, claim):
        """A slow signer may extend only a live lease, never the original queue deadline."""
        with self._cursor(actor) as cur:
            cur.execute("""SELECT id FROM desktop_inference
                        WHERE id=%s AND org_id=%s AND user_id=%s AND image_async
                        AND image_claim=%s AND phase='reserved' AND actual IS NULL FOR UPDATE""",
                        (actor.request_id, actor.org_id, actor.user_id, claim))
            if not cur.fetchone():
                return 'lost'
            cur.execute("""UPDATE desktop_inference SET
                        image_due=clock_timestamp()+make_interval(secs=>%s)
                        WHERE id=%s AND image_due>clock_timestamp()
                        AND created_at>clock_timestamp()-make_interval(secs=>%s)""",
                        (settings.chat_image_submission_lease_seconds, actor.request_id,
                         settings.chat_image_queue_timeout_seconds))
            if cur.rowcount:
                return 'ok'
            return 'timeout' if self._queue_timed_out(cur, actor) else 'expired'

    @staticmethod
    def _queue_timed_out(cur, actor):
        cur.execute("""SELECT created_at<=clock_timestamp()-make_interval(secs=>%s) AS expired
                    FROM desktop_inference WHERE id=%s""",
                    (settings.chat_image_queue_timeout_seconds, actor.request_id))
        return cur.fetchone()['expired']

    def dispatch(self, actor, *, claim=None):
        try:
            with self._cursor(actor) as cur:
                self._member(cur, actor)
                row = self._row(cur, actor)
                if (row['phase'] != 'reserved' or row['image_async'] != (claim is not None)
                        or row['image_claim'] != claim):
                    raise InferenceError(409, 'request_in_progress', '禁止重复提交')
                cur.execute("""UPDATE desktop_inference SET phase='submitting',image_input=NULL,updated_at=now()
                               WHERE id=%s AND (NOT image_async OR (image_due > clock_timestamp()
                               AND created_at>clock_timestamp()-make_interval(secs=>%s)))""",
                            (actor.request_id, settings.chat_image_queue_timeout_seconds))
                if not cur.rowcount:
                    if self._queue_timed_out(cur, actor):
                        raise InferenceError(409, 'image_queue_timeout', '图片任务排队超时')
                    raise InferenceError(409, 'image_claim_expired', '图片任务执行权已过期')
            if claim is not None:
                publish_image(self.redis, actor)
        except InferenceError as exc:
            if exc.status == 403 and claim is None:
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

    def release_unsubmitted(self, actor, *, claim=None):
        return self._settle(actor, 0, {}, 'refunded', reserved_only=True, claim=claim)

    def _settle(self, actor, actual, usage, phase, *, reserved_only=False, claim=None):
        if not isinstance(usage, dict) or not usage.keys() <= METRICS or any(
                type(v) is not int or v < 0 for v in usage.values()):
            raise ValueError('Invalid usage')
        with self._cursor(actor) as cur:
            # Keep lock order consistent with dispatch even for disabled employees.
            cur.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (actor.user_id,))
            row = self._row(cur, actor)
            if reserved_only and row['image_claim'] != claim:
                return False
            settled = self._settle_row(cur, actor, row, actual, usage, phase, reserved_only)
            if settled and self.archive_outputs and phase == 'confirmed':
                from services.desktop_output_archive import schedule_archive
                schedule_archive(cur, actor, row)
        if settled and row['image_async']:
            publish_image(self.redis, actor)
        return settled

    def cancel_image(self, actor, request_id):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute('''SELECT * FROM desktop_inference WHERE id=%s AND org_id=%s
                        AND user_id=%s AND image_async FOR UPDATE''',
                        (request_id, actor.org_id, actor.user_id))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到图片任务')
            if row['actual'] is not None:
                return _receipt(row)
            if row['phase'] != 'reserved':
                raise InferenceError(409, 'task_already_running', '任务已开始', request_id=str(request_id))
            order = Principal(actor.org_id, actor.user_id, str(request_id))
            self._settle_row(cur, order, row, 0, {}, 'refunded', True)
        publish_image(self.redis, order)
        return dict(request_id=str(request_id), phase='refunded', actual=0)

    @staticmethod
    def _settle_row(cur, actor, row, actual, usage, phase, reserved_only):
        if row['actual'] is not None or (reserved_only and row['phase'] != 'reserved'):
            return False
        if phase == 'confirmed' and row['phase'] == 'reserved':
            raise ValueError('No dispatch evidence')
        if phase == 'confirmed' and row['route'] == _CHAT:
            if row['model_id'] in KIE_CHATS:
                actual, usage = _apply_carry(cur, actor, actual, row['maximum'], usage, 'kie')
            elif row['price_version'] == _BAILIAN_VERSION:
                if actual != bailian_credits(row['model_id'], usage):
                    raise ValueError('Bailian charge does not match receipt')
                actual, usage = _apply_carry(cur, actor, actual, row['maximum'], usage, 'bailian')
                if fully_priced(row['model_id'], usage):
                    usage['bailian_cost_nano_cny'] = cost_units(row['model_id'], usage)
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
        cur.execute("""UPDATE desktop_inference SET phase=%s,actual=%s,usage=%s,updated_at=now(),
                    image_input=NULL,image_due=CASE WHEN image_async THEN clock_timestamp() END
                    WHERE id=%s""", (phase, actual, Jsonb(usage), actor.request_id))
        return True

    def usage(self, actor, since, until):
        with self._cursor(actor, Kind.RUNTIME_ADMIN) as cur:
            self._member(cur, actor, admin=True)
            return organization_usage(cur, actor.org_id, since, until)

    def expire_kie_hold(self, actor):
        """Company absorbs unresolved cost. Race settlement under its original locks."""
        with self._cursor(actor) as cur:
            cur.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (actor.user_id,))
            row = self._row(cur, actor)
            if (row['actual'] is not None or row['route'] != _CHAT or row['image_async']
                    or row['model_id'] not in KIE_CHATS or row['provider_id'] is not None
                    or row['usage'] != {} or row['phase'] not in ('submitting', 'unknown')):
                return False
            # Only reservations made under the new policy. Never enlist generic lock expiry.
            cur.execute("""SELECT id FROM credit_transactions
                        WHERE id=%s AND type='lock' AND status='pending' AND reason=%s
                        AND expires_at IS NULL AND %s <= now()-interval '1 hour' FOR UPDATE""",
                        (row['tx_id'], _KIE_HOLD, row['created_at']))
            if not cur.fetchone():
                return False
            return self._settle_row(cur, actor, row, 0, {}, 'refunded', False)

    def pending(self, seconds, limit=100):
        if seconds < 0 or not 1 <= limit <= 500:
            raise ValueError('Invalid reconciliation window')
        with _scoped_cursor(self.pool, DatabaseScope(None, None, Kind.WORKER)) as cur:
            cur.execute("""SELECT id,user_id,org_id,phase,model_id,provider_id,maximum,route,
                        (route='/api/v1/chat/completions' AND provider_id IS NULL
                         AND phase IN ('unknown','submitting')
                         AND created_at <= now()-interval '1 hour') AS chat_due
                        FROM desktop_inference WHERE actual IS NULL
                        AND (NOT image_async OR (phase IN ('unknown','submitting') AND provider_id IS NULL))
                        AND (updated_at < now()-make_interval(secs=>%s)
                             OR (route='/api/v1/chat/completions' AND provider_id IS NULL
                                 AND phase IN ('unknown','submitting')
                                 AND updated_at < created_at + interval '1 hour'
                                 AND created_at <= now()-interval '1 hour'))
                        ORDER BY updated_at,id LIMIT %s""", (seconds, limit))
            return [(Principal(str(r['org_id']), str(r['user_id']), str(r['id'])), r)
                    for r in cur.fetchall()]

    def status(self, actor, request_id):
        with self._cursor(actor) as cur:
            self._member(cur, actor)
            cur.execute("""SELECT phase,actual,usage,image_async FROM desktop_inference
                        WHERE id=%s AND org_id=%s AND user_id=%s""",
                        (request_id, actor.org_id, actor.user_id))
            row = cur.fetchone()
            if not row:
                raise InferenceError(404, 'not_found', '未找到请求')
            return _public(row)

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
            cur.execute("""SELECT id,user_id,org_id,model_id,maximum,image_async FROM desktop_inference
                        WHERE provider_id=%s AND route LIKE '/api/v1/images/%%'
                        AND (actual IS NULL OR image_async)""", (provider_id,))
            row = cur.fetchone()
            if row and row['image_async']:
                # One scheduler owns the supplier query. A duplicate callback never
                # bypasses the active SQL claim, resets a lease or reopens a result.
                cur.execute("""UPDATE desktop_inference SET image_due=clock_timestamp()
                            WHERE id=%s AND image_claim IS NULL AND actual IS NULL
                            AND image_due>clock_timestamp()""", (row['id'],))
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
