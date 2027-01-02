"""Price each provider attempt once and commit fractions with the website turn."""

from decimal import Decimal, InvalidOperation

from core.db_scope import AsyncScopedConnectionPool
from psycopg.rows import dict_row
from services.desktop_bailian_rates import POINT_UNITS, cost_units
from services.model_cache_usage import public_details

_MICROS = 1_000_000


class MeteredUsage(dict):
    """The additional calculation state is never a JSON key or a replay credential."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.nano = self.kie = self.pending = self.priced = 0
        # Restored legacy counters lack per-attempt model provenance.
        self.legacy = bool(self.get('prompt_tokens') or self.get('completion_tokens')
                           or self.get('api_credits'))


class TurnMeter:
    """One stream, replacing cumulative snapshots rather than adding repeated frames."""

    def __init__(self):
        self.previous = {}

    def observe(self, usage, chunk):
        attempt = getattr(chunk, 'attempt_context', None)
        provider = getattr(attempt, 'provider', None)
        model = getattr(attempt, 'model_id', None)
        charge = getattr(chunk, 'credits_consumed', None)
        if not isinstance(usage, MeteredUsage) or provider not in ('dashscope', 'kie'):
            return False
        fields = public_details(chunk).get('prompt_tokens_details', {})
        counts = {}
        for key in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_creation_input_tokens'):
            number = fields.get(key, getattr(chunk, key, 0))
            if type(number) is int and (number > 0 or key in fields):
                counts[key] = number
        for name, count in (getattr(chunk, 'builtin_tool_usage', None) or {}).items():
            if type(count) is int and count > 0:
                counts[f'{name}_calls'] = count
        if not counts and charge is None:
            return True
        old, prior = self.previous.get(attempt.attempt_id, ({}, None))
        for key, number in counts.items():
            usage[key] = usage.get(key, 0) + number - old.get(key, 0)
        snapshot = {**old, **counts}
        if provider == 'dashscope':
            value = cost_units(model, dict({'prompt_tokens': 0, 'completion_tokens': 0}, **snapshot))
            usage.nano += (value or 0) - (prior or 0)
        else:
            value = prior
            if charge is not None:
                try:
                    amount = Decimal(str(charge)) * _MICROS
                    if not amount.is_finite() or not 0 <= amount <= 2**53 or amount != int(amount):
                        raise ValueError()
                    value = int(amount)
                except (InvalidOperation, ValueError):
                    value = None
            usage.kie += (value or 0) - (prior or 0)
            if value is not None:
                usage['api_credits'] = usage.kie / _MICROS
        if old or attempt.attempt_id in self.previous:
            usage.pending -= int(prior is None)
            usage.priced -= int(prior is not None)
        usage.pending += int(value is None)
        usage.priced += int(value is not None)
        self.previous[attempt.attempt_id] = snapshot, value
        return True


def net_micros(usage):
    if isinstance(usage, MeteredUsage) and hasattr(usage, 'restored_micros'):
        return usage.restored_micros
    if not isinstance(usage, MeteredUsage) or usage.legacy or usage.pending or not usage.priced:
        return None
    return (usage.nano * _MICROS + POINT_UNITS // 2) // POINT_UNITS + usage.kie


def settlement_snapshot(usage, org_id):
    """Only the terminal checkpoint stores the pre-carry total, never the wallet balance."""
    micros = net_micros(usage)
    if not org_id or micros is None:
        return {}
    if not 0 <= micros <= 2_147_483_647 * _MICROS:
        raise RuntimeError('ACTOR_SETTLEMENT_AMOUNT_INVALID')
    return {'_chat_settlement': {'version': 1, 'micros': micros}}


def restore_settlement(payload, *, task, claim, boundary):
    """Accept only a commit_ready checkpoint read through the current fenced task."""
    if '_chat_settlement' not in payload:
        return payload
    record = payload['_chat_settlement']
    owner = payload.get('_task_usage')
    if (boundary != 'before_commit' or payload.get('checkpoint_kind') != 'commit_ready'
            or not task.get('org_id') or not task.get('user_id')
            or any(str(task.get(key)) != str(getattr(claim, attr)) for key, attr in (
                ('id', 'task_id'), ('conversation_id', 'conversation_id'), ('turn_id', 'turn_id'),
                ('input_message_id', 'input_message_id'), ('execution_token', 'execution_token')))
            or (owner is not None and (not isinstance(owner, dict)
                or owner.get('owner_task_id') != str(claim.task_id)))):
        raise RuntimeError('ACTOR_SETTLEMENT_SCOPE_INVALID')
    if (not isinstance(record, dict) or set(record) != {'version', 'micros'}
            or type(record['version']) is not int or record['version'] != 1
            or type(record['micros']) is not int or not 0 <= record['micros'] <= 2_147_483_647 * _MICROS
            or type(payload.get('credits_cost')) is not int
            or record['micros'] // _MICROS != payload['credits_cost']
            or not isinstance(payload.get('usage'), dict)):
        raise RuntimeError('ACTOR_SETTLEMENT_AMOUNT_INVALID')
    usage = MeteredUsage(payload['usage'])
    usage.restored_micros = record['micros']
    return {**payload, 'usage': usage}


async def commit_with_fraction(database, task, params, micros):
    """Preserve the original RPC's ownership fence, terminal receipt and rollback."""
    scope = database.scope
    employee = (scope.org_id, scope.actor_user_id)
    pool = AsyncScopedConnectionPool(database.pool, scope)
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        # Match commit_generation_turn's lock order, then desktop's wallet order.
        await cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (task['conversation_id'],))
        await cur.execute("""SELECT id FROM tasks WHERE id=%s AND conversation_id=%s
                          AND org_id=%s AND user_id=%s FOR UPDATE""",
                          (params['p_task_id'], task['conversation_id'], *employee))
        if not await cur.fetchone():
            raise RuntimeError('ACTOR_COMMIT_SCOPE_MISMATCH')
        await cur.execute('SELECT id FROM users WHERE id=%s FOR UPDATE', (scope.actor_user_id,))
        await cur.execute("""SELECT carry_micros FROM desktop_kie_carry
                           WHERE org_id=%s AND user_id=%s FOR UPDATE""", employee)
        row = await cur.fetchone()
        debit, carry = divmod((row['carry_micros'] if row else 0) + micros, _MICROS)
        await cur.execute("""SELECT public.commit_generation_turn(
            %(p_task_id)s, %(p_execution_token)s, %(p_output_message_id)s,
            %(p_result_content)s, %(p_usage)s, %(p_credits_cost)s, %(p_tool_digest)s) AS receipt""",
            {**params, 'p_credits_cost': debit})
        receipt = (await cur.fetchone())['receipt']
        if receipt['outcome'] == 'committed':
            await cur.execute("""INSERT INTO desktop_kie_carry (org_id,user_id,carry_micros)
                             VALUES (%s,%s,%s) ON CONFLICT (org_id,user_id)
                             DO UPDATE SET carry_micros=excluded.carry_micros RETURNING carry_micros""",
                             (*employee, carry))
            if not await cur.fetchone():
                raise RuntimeError('ACTOR_CARRY_UPDATE_FAILED')
        return receipt
