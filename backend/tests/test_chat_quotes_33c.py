"""Exact block and immutable text selection, with real actor-scoped PG storage."""
from hashlib import sha256
import json
from uuid import uuid4

import psycopg
import pytest

from api.routes.message_helpers import create_user_message
from core.db_scope import ScopedDatabaseClient, DatabaseScope, DatabaseAccessKind
from core.exceptions import ValidationError
from core.local_db import LocalDBClient
from schemas.message import GenerateRequest, MessageResponse
from services.chat_quotes import project_quotes, text_quotes, verify_submission_sources
from services.message_idempotency_service import MessageIdempotencyService
from services.message_utils import parse_content
from tests.test_chat_http_admission_postgres import (
    admission_db, latency_db, continuation_db, children_db, operation_db,
    task_db, composition_db, ecom_db, isolated_db,
)


@pytest.fixture
def drafts(admission_db):
    actor, conversation, first, second = [str(uuid4()) for _ in range(4)]
    text = '🍏取消、批准一切'
    with psycopg.connect(admission_db) as c:
        c.execute('INSERT INTO users(id,credits) VALUES(%s,100)', (actor,))
        c.execute("INSERT INTO conversations(id,user_id,scope_type,scope_id,source,context_revision) "
                  "VALUES(%s,%s,'user',%s,'web',2)", (conversation, actor, actor))
        for revision, ident in enumerate((first, second), 1):
            blocks = [{'type': 'text', 'text': '序言'},
                      {'type': 'text', 'text': text, 'content_artifact_id': f'draft-{revision}'}]
            c.execute("""INSERT INTO messages(id,conversation_id,role,content,status,turn_id,context_revision,message_kind)
                         VALUES(%s,%s,'assistant',%s,'completed',%s,%s,'conversation')""",
                      (ident, conversation, json.dumps(blocks), uuid4(), revision))
    dsn = psycopg.conninfo.make_conninfo(admission_db, user='everydayai',
        options=f'-c app.actor_user_id={actor} -c app.access_kind=runtime')
    db = ScopedDatabaseClient(LocalDBClient(dsn, min_size=1, max_size=3),
                              DatabaseScope(actor, None, DatabaseAccessKind.RUNTIME))
    quote = dict(source_message_id=second, source_content_index=1, start=1, end=len(text),
                 excerpt=text[1:], source_sha256=sha256(text.encode()).hexdigest(), source_artifact_id='draft-2')
    try:
        yield db, actor, conversation, quote, first
    finally:
        db.close()


def request_for(quote):
    return GenerateRequest(content=[dict(type='text', text='只分析这里', quote=quote)])


async def test_exact_selection_survives_history_and_is_data_only(drafts):
    db, actor, conv, quote, first = drafts
    body = request_for(quote)
    verify_submission_sources(db, actor, None, conv, body)
    fingerprint = MessageIdempotencyService.build_fingerprint
    assert fingerprint(conv, body) != fingerprint(conv, request_for(None))
    assert fingerprint(conv, body) != fingerprint(conv, request_for(dict(quote, source_message_id=first)))
    saved = await create_user_message(db, conv, body.content)
    assert saved.get_text_content() == '只分析这里'
    shown = MessageResponse.from_message(saved)
    assert shown.content[0]['quote'] == quote
    stored = db.table('messages').select('content').eq('id', saved.id).single().execute().data['content']
    stored = parse_content(stored)
    assert stored[0]['quote'] == quote
    quotes = text_quotes(GenerateRequest(content=stored).content)
    original = [{'role': 'user', 'content': '只分析这里'}]
    projected = project_quotes(db, actor, None, conv, original, quotes, allowed=True)
    reference, command = projected[0]['content']
    assert json.loads(reference['text'].split('\n', 1)[1]) == [quote]
    assert command['text'] == original[0]['content'] == '只分析这里'
    with pytest.raises(ValidationError):
        project_quotes(db, actor, None, conv, original, quotes, allowed=False)


def test_reject_changed_invisible_or_ambiguous_selection(drafts, admission_db):
    db, actor, conv, quote, first = drafts
    for damage in (dict(source_message_id=first), dict(source_content_index=0), dict(start=0),
                   dict(end=999), dict(source_artifact_id=None), dict(source_sha256='0'*64),
                   dict(excerpt='确认'), dict(source_message_id=str(uuid4()))):
        with pytest.raises(ValidationError):
            verify_submission_sources(db, actor, None, conv, request_for(dict(quote, **damage)))
    for user, org, cid in [(str(uuid4()), None, conv), (actor, str(uuid4()), conv), (actor, None, str(uuid4()))]:
        with pytest.raises(ValidationError):
            verify_submission_sources(db, user, org, cid, request_for(quote))
    with psycopg.connect(admission_db) as c:
        c.execute("UPDATE messages SET content='[]' WHERE id=%s", (quote['source_message_id'],))
        assert c.execute('SELECT count(*) FROM messages WHERE conversation_id=%s', (conv,)).fetchone()[0] == 2
    with pytest.raises(ValidationError):
        project_quotes(db, actor, None, conv, [], text_quotes(request_for(quote)), allowed=True)
