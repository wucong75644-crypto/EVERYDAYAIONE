"""Run website billing with synthetic streams and a private socket-only PostgreSQL."""
import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from core.db_scope import DatabaseAccessKind, DatabaseScope
from services.adapters.types import StreamChunk
from services.handlers.chat.execution_engine import _accumulate_usage
from services.handlers.chat.stream_session import StreamTotals
from services.website_chat_cost import TurnMeter, commit_with_fraction, net_micros
from tests.test_desktop_ledger import balance, kie_order, pool, subject  # noqa: F401


def test_website_multi_turn_discount_and_credited_snapshot():
    totals = StreamTotals()
    for i in range(3):
        context = SimpleNamespace(provider='dashscope', model_id='qwen3.8-flash', attempt_id=str(i))
        chunk = StreamChunk(prompt_tokens=100000, completion_tokens=1000,
                            prompt_tokens_details={'cached_tokens': 90000,
                                                   'cache_creation_input_tokens': 2000},
                            attempt_context=context)
        _accumulate_usage(totals, chunk, TurnMeter())
    assert totals.usage.nano == 3 * (8000*800+90000*100+2000*1250+1000*2700)
    assert net_micros(totals.usage) == 1765714
    for i in range(2):
        context = SimpleNamespace(provider='kie', model_id='gemini-3.8-flash', attempt_id=str(i))
        meter = TurnMeter()
        for amount in (0.08, 0.12, 0.12):
            _accumulate_usage(totals, StreamChunk(credits_consumed=amount, attempt_context=context), meter)
    assert net_micros(totals.usage) == 2005714
    assert net_micros({'cached_tokens': 0}) is None
    assert net_micros({'kie_cost_micros': 50, 'unpriced_attempt': True}) is None


async def test_shared_fraction_with_atomic_website_rpc(pool, subject):
    ledger, a = subject
    first = kie_order(ledger, a)
    ledger.finish(first, Decimal('0.9'), {})
    conv, task, reply, token, turn, prompt = [uuid4() for _ in range(6)]
    with pool.connection() as conn, conn.transaction():
        conn.execute("""ALTER TABLE conversations ADD active_serial_task_id uuid, ADD actor_updated_at timestamptz;
        ALTER TABLE messages ADD is_error boolean, ADD reply_to_message_id uuid, ADD turn_id uuid;
        ALTER TABLE credits_history ADD id uuid PRIMARY KEY DEFAULT gen_random_uuid();
        CREATE TABLE tasks(id uuid PRIMARY KEY, conversation_id uuid, user_id uuid, org_id uuid,
          status text, type text, assistant_message_id uuid, delivery_context jsonb, input_message_id uuid,
          turn_id uuid, model_id text, execution_token uuid, lease_expires_at timestamptz, terminal_reason text,
          credits_used int, total_credits int, result jsonb);
        CREATE FUNCTION close_generation_turn(uuid,uuid,uuid) RETURNS jsonb LANGUAGE plpgsql AS $$
          BEGIN UPDATE tasks SET status='completed' WHERE id=$2; RETURN '{}'::jsonb; END $$;""")
        conn.execute((Path(__file__).parents[1]/'migrations/399_chat_credit_task_link.sql').read_text())
        conn.execute('INSERT INTO conversations(id,user_id,org_id) VALUES (%s,%s,%s)', (conv,a.user_id,a.org_id))
        conn.execute("""INSERT INTO tasks VALUES (%s,%s,%s,%s,'running','chat',%s,'{"actor":true}',%s,%s,
                        'qwen3.8-flash',%s,now()+interval '10 minutes')""",
                     (task,conv,a.user_id,a.org_id,reply,prompt,turn,token))
        conn.execute("""INSERT INTO messages(id,conversation_id,org_id,role,reply_to_message_id,turn_id)
                        VALUES (%s,%s,%s,'assistant',%s,%s)""",(reply,conv,a.org_id,prompt,turn))
    async def role(conn):
        await conn.execute('SET ROLE everydayai')
    async with AsyncConnectionPool(pool.conninfo, configure=role, kwargs={'autocommit': True}) as ap:
        db = SimpleNamespace(pool=ap, scope=DatabaseScope(a.user_id, a.org_id, DatabaseAccessKind.RUNTIME))
        params = dict(p_task_id=task,p_execution_token=token,p_output_message_id=reply,p_result_content=Jsonb([]),
                      p_usage=Jsonb({}),p_tool_digest=None,p_credits_cost=99)
        async def commit(values):
            return await commit_with_fraction(db, {'conversation_id':conv}, values, 350000)
        assert (await commit(dict(params, p_execution_token=uuid4())))['outcome'] == 'ownership_lost'
        rows = await asyncio.gather(commit(params),commit(params))
        assert sorted(r['outcome'] for r in rows) == ['already_committed','committed']
        assert all(r['credits_cost'] == 1 for r in rows)
    assert balance(pool, a) == 99
    after = kie_order(ledger, a)
    ledger.finish(after, Decimal('0.75'), {})
    assert balance(pool, a) == 98
    assert ledger.status(a,after.request_id)['usage']['kie_carry_micros'] == 0


def test_split_kie_receipt_and_duplicate_final_are_ephemeral():
    import json
    totals = StreamTotals()
    attempt = SimpleNamespace(provider='kie', model_id='test', attempt_id='one')
    meter = TurnMeter()
    chunk = StreamChunk(prompt_tokens=1000, completion_tokens=20,
                        prompt_tokens_details={'cached_tokens': 600}, attempt_context=attempt)
    for _ in range(2):
        _accumulate_usage(totals, chunk, meter)
    assert net_micros(totals.usage) is None
    for _ in range(2):
        _accumulate_usage(totals, StreamChunk(credits_consumed=0.31, attempt_context=attempt), meter)
    assert net_micros(totals.usage) == 310000
    saved = json.loads(json.dumps(Jsonb(totals.usage).obj))
    assert saved == dict(totals.usage) == dict(prompt_tokens=1000, completion_tokens=20,
                                                cached_tokens=600, api_credits=0.31)
    assert net_micros(saved) is None


def test_commit_ready_restart_keeps_verified_fraction():
    import json
    import pytest
    from services.website_chat_cost import settlement_snapshot, restore_settlement
    from services.handlers.chat.executor import _generation_outcome_from_replay
    totals = StreamTotals()
    attempt = SimpleNamespace(provider='kie', model_id='test', attempt_id='one')
    TurnMeter().observe(totals.usage, StreamChunk(credits_consumed=1.31, attempt_context=attempt))
    task = dict(id='task', org_id='org', user_id='employee', turn_id='turn', conversation_id='conv',
                input_message_id='input', execution_token='current')
    claim = SimpleNamespace(task_id='task', turn_id='turn', conversation_id='conv',
                            input_message_id='input', execution_token='current')
    saved = json.loads(json.dumps(dict(checkpoint_kind='commit_ready', usage=totals.usage, credits_cost=1,
                                       result_content=[], **settlement_snapshot(totals.usage, task['org_id']))))
    def restore(data, owner=task):
        return _generation_outcome_from_replay(restore_settlement(data, task=owner, claim=claim,
                                                                  boundary='before_commit'))
    assert saved['_chat_settlement'] == {'version': 1, 'micros': 1310000}
    assert net_micros(restore(saved).usage) == 1310000
    assert '_chat_settlement' not in restore(saved).usage
    for invalid in [False, -1, 10000, 2000000, 1310000.0, '1310000']:
        with pytest.raises(RuntimeError, match='AMOUNT_INVALID'):
            restore(dict(saved, _chat_settlement=dict(version=1, micros=invalid)))
    with pytest.raises(RuntimeError, match='SCOPE_INVALID'):
        restore(saved, dict(task, id='foreign'))
    with pytest.raises(RuntimeError, match='SCOPE_INVALID'):
        restore(dict(saved, _task_usage=dict(owner_task_id='foreign')))
    del saved['_chat_settlement']
    assert restore(saved).credits_cost == 1 and net_micros(restore(saved).usage) is None
