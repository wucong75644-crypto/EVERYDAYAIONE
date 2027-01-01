"""The single-file capability stays private through the real queue and ledger."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.test_single_file_kernel import manager, staged_csv  # noqa: F401
from api.routes.single_file_turn import SingleFileRequest
from core.config import get_settings
from core.local_db import LocalDBClient
from services.adapters.types import StreamChunk, ToolCallDelta
from services.conversation_execution import GenerationClaim
from services.file_executor import FileExecutor
from services.handlers.chat import single_file_session as session
from services.handlers.chat.actor_enqueue import enqueue_web_chat
from services.message_idempotency_service import MessageIdempotencyService
from services import single_file_turn as web
from services.workspace_coordination import workspace_lock_sync
from tests.test_chat_actor_enqueue import _Handler, _metadata
from tests.test_message_idempotency_service import _request
from tests.test_single_file_turn_postgres import single_db, postgres_socket  # noqa: F401


class ReadTable:
    def open_chat(self, request):
        self.request = request
        return self

    async def stream_chat(self, **kwargs):
        await self.request.before_provider()
        assert {t['function']['name'] for t in kwargs['tools']} == {'code_execute'}
        if kwargs['messages'][-1]['role'] == 'user':
            yield StreamChunk(tool_calls=[ToolCallDelta(
                index=0, name='code_execute', id='analysis', arguments_delta=json.dumps({
                    "code": "print(pd.read_csv('one.csv').to_string(index=False))",
                    "description": "读取表格"}))],
                finish_reason='tool_calls')
        else:
            assert 'pencil' in kwargs['messages'][-1]['content']
            assert 'DO_NOT_INCLUDE' not in str(kwargs)
            yield StreamChunk(content='pencil', finish_reason='stop')

    async def close(self):
        pass


@pytest.fixture(scope="module")
def settlement(single_db):
    migrations = Path(__file__).parents[1] / 'migrations'
    with psycopg.connect(single_db) as conn:
        conn.execute("""
            SET LOCAL ROLE everydayai;
            ALTER TYPE credits_change_type ADD VALUE IF NOT EXISTS 'conversation_cost';
            ALTER TABLE credits_history ADD COLUMN id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                ADD COLUMN related_id uuid;
            ALTER TABLE tasks ADD COLUMN IF NOT EXISTS total_credits integer,
                ADD COLUMN IF NOT EXISTS terminal_reason text;
        """)
        source = (migrations / '120_turn_revision_foundation.sql').read_text()
        start = source.index('CREATE OR REPLACE FUNCTION close_generation_turn(')
        conn.execute(source[start:source.index('$$;', start) + 3])
        conn.execute((migrations / '399_chat_credit_task_link.sql').read_text())


@pytest.mark.parametrize("revoke_waiting", [False, True])
@pytest.mark.asyncio
async def test_selection_to_private_readback_and_revocation(monkeypatch, tmp_path, single_db, settlement, revoke_waiting, staged_csv):
    user, conv, prompt, reply, turn = [str(uuid4()) for _ in range(5)]
    with psycopg.connect(single_db) as conn:
        conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS scope_id uuid")
        conn.execute("INSERT INTO users(id,credits) VALUES (%s,100)", (user,))
        conn.execute("INSERT INTO conversations(id,user_id) VALUES(%s,%s)", (conv,user))
    settings = get_settings()
    monkeypatch.setattr(settings, 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(settings, 'single_file_turn_enabled', True)
    monkeypatch.setattr(settings, 'file_workspace_enabled', True)
    monkeypatch.setattr(settings, 'sandbox_enabled', True)
    monkeypatch.setattr(web, 'enabled', lambda: True)
    monkeypatch.setattr(session, 'enabled', lambda: True)
    monkeypatch.setattr(session, 'get_model_gateway', ReadTable)
    monkeypatch.setattr('services.handlers.chat.actor_enqueue._publish_wakeup', AsyncMock())
    files = FileExecutor(str(tmp_path), user, None)
    files.resolve_safe_path('one.csv').write_text('product,count\npencil,12\n')
    files.resolve_safe_path('two.csv').write_text('DO_NOT_INCLUDE,13\n')
    ctx = SimpleNamespace(user_id=user, org_id=None)
    db = LocalDBClient(single_db)
    try:
        body = SingleFileRequest(content=[{'type':'text', 'text':'表里有什么'}],
            generation_type='chat', client_request_id='read-table', client_task_id='one-file',
            assistant_message_id=reply, single_file_ref=web.select(ctx, 'one.csv'))
        service = MessageIdempotencyService(db, user, None)
        request = service.claim(_request(), conv, body)
        grant = web.prepare_grant(db, ctx, conv, body.single_file_ref, request)
        with psycopg.connect(single_db) as conn:
            conn.execute("""INSERT INTO messages(id,conversation_id,role,content,status)
                VALUES(%s,%s,'user','[]','completed'),(%s,%s,'assistant','[]','pending')""",
                (prompt,conv,reply,conv))
        handler = _Handler()
        handler.db, handler.org_id = db, None
        meta = _metadata()
        meta.client_task_id, meta.input_message_id, meta.turn_id = body.client_task_id, prompt, turn
        meta.single_file_grant = grant
        await enqueue_web_chat(handler=handler, external_task_id=body.client_task_id,
            message_id=reply, conversation_id=conv, user_id=user, model_id='test', content=body.content,
            params={}, metadata=meta, task_protocol='model_directed')
        with psycopg.connect(single_db) as conn:
            raw = conn.execute('SELECT claim_next_single_file_turn_v1(%s)',(conv,)).fetchone()[0]
        claim = GenerationClaim.from_rpc(raw, conv, 'serial')
        task = db.table('tasks').select('*').eq('id', claim.task_id).single().execute().data
        handler._calculate_credits = lambda usage: 3
        scope = SimpleNamespace(context_scope='user', actor_user_id=user, workspace_owner_id=user,
                                personal_context_allowed=True)
        handler.execution_scope, handler._workspace_user_id = scope, user
        runner = session.RestrictedTurn(handler, claim, task, asyncio.Event())
        if revoke_waiting:
            await runner.authorize()
            read = Mock(wraps=session.original)
            monkeypatch.setattr(session, 'original', read)
            started = asyncio.Event()

            async def waiting_reader():
                started.set()
                return await runner.read()

            with workspace_lock_sync(files.workspace_root):
                pending = asyncio.create_task(waiting_reader())
                await asyncio.wait_for(started.wait(), timeout=2)
                assert not pending.done()
                assert web.access_result(db, ctx, conv, revoke=True) == {'status': 'revoked'}
            with pytest.raises(PermissionError):
                await asyncio.wait_for(pending, timeout=3)
            read.assert_not_called()
            assert web.access_result(db, ctx, conv) == {'status': 'unavailable'}
            return
        outcome = await runner.run(body.content[0].text, 'test')
        assert outcome.result_content == [{'type':'text', 'text':web.STATUS}]
        assert web.access_result(db,ctx,conv)['status'] == 'unavailable'
        with psycopg.connect(single_db) as conn:
            stored = conn.execute('SELECT result FROM tool_invocations WHERE task_id=%s',(claim.task_id,)).fetchone()
            assert stored and 'pencil' not in str(stored)
            args = (claim.task_id, claim.execution_token, reply, Jsonb(outcome.result_content),
                    Jsonb(outcome.usage), outcome.credits_cost, None)
            sql = 'SELECT commit_generation_turn(%s,%s,%s,%s,%s,%s,%s)'
            assert conn.execute(sql, args).fetchone()[0]['outcome'] == 'committed'
        with psycopg.connect(single_db) as conn:
            assert conn.execute(sql, args).fetchone()[0]['outcome'] == 'already_committed'
            assert conn.execute('SELECT credits FROM users WHERE id=%s', (user,)).fetchone() == (97,)
            assert conn.execute(
                'SELECT related_id::text,change_amount FROM credits_history WHERE user_id=%s',
                (user,)).fetchall() == [(claim.task_id, -3)]
            assert conn.execute(
                'SELECT status,content::jsonb,credits_cost FROM messages WHERE id=%s',
                (reply,)).fetchone() == ('completed', outcome.result_content, 3)
        with pytest.raises(PermissionError):
            await runner.authorize()
        assert web.access_result(db,ctx,conv) == {'status':'available','text':'pencil'}
        assert web.access_result(db,ctx,conv,revoke=True)['status'] == 'revoked'
        assert web.access_result(db,ctx,conv)['status'] == 'unavailable'
        with pytest.raises(PermissionError):
            await runner.authorize()
    finally:
        db.pool.close()
