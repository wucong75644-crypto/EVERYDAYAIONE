"""Personal card replacement against the isolated authoring database."""
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb

from services.skills import chat_creation as chat
from services.skills.chat_replacement import replace_personal, validate_selection
from tests.test_skill_personal_postgres import environment, postgres_socket, proposal  # noqa: F401


def test_model_reference_requires_matching_selection():
    prior = str(uuid4())
    data = dict(proposal_id=prior, version=1, content_sha256='a' * 64, message_id=str(uuid4()))
    args = dict(name='new', description='method', body='steps')
    for reference, call in [(None, 'c'), (uuid4(), 'c'), (prior, ''), (prior, None)]:
        with pytest.raises(ValueError, match='SELECTION_REQUIRED'):
            validate_selection(chat.ChatSkillCandidate(**args, supersedes_change_set_id=reference), data, call)
    validate_selection(chat.ChatSkillCandidate(**args, supersedes_change_set_id=prior), data, 'c')


def _seed(env):
    old, content = proposal(env)
    mid = uuid4()
    with env.pool.connection(privileged=True) as conn:
        conn.execute("""CREATE TABLE messages(id UUID PRIMARY KEY, conversation_id UUID, role TEXT, content JSONB);
            GRANT SELECT,UPDATE ON messages TO everydayai""")
        conn.execute("INSERT INTO messages VALUES(%s,%s,'assistant',%s)",
                     (mid, env.conversation, Jsonb([{'type': 'skill_proposal', 'proposal_id': str(old)}])))
    return dict(proposal_id=str(old), message_id=str(mid), version=1, content_sha256=chat.content_digest(content))


def _replace(env, selection, call='call', body='new steps'):
    candidate = chat.ChatSkillCandidate(name='new', description='new description', body=body,
                                        supersedes_change_set_id=selection['proposal_id'])
    result = replace_personal(env.service(org_id=env.org), str(env.conversation), candidate, selection, call, [])
    return result.metadata['skill_chat_proposal']


def test_same_call_replays_without_reviving_prior(environment):
    env = environment
    prior = _seed(env)
    with ThreadPoolExecutor(2) as workers:
        first, second = workers.map(lambda _: _replace(env, prior), range(2))
    assert first == second and first['status'] == 'awaiting_confirmation'
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        _replace(env, prior, body='changed')
    service = env.service(org_id=env.org)
    with pytest.raises(ValueError, match='STALE'):
        service.commit_chat_proposal(proposal_id=UUID(prior['proposal_id']), expected_version=1,
                                     content_sha256=prior['content_sha256'], target_scope='personal')
    with env.pool.connection(privileged=True) as conn:
        assert conn.execute("SELECT count(*) FROM skill_chat_proposals").fetchone() == (2,)
        status, reason, result = conn.execute("SELECT status, decision_reason, result FROM skill_chat_proposals WHERE id=%s",
                                              (prior['proposal_id'],)).fetchone()
        assert (status, reason) == ('expired', 'superseded')
        assert result['superseded_by']['proposal_id'] == first['id'] and 'new steps' not in str(result)
        digest, = conn.execute('SELECT content_sha256 FROM skill_chat_proposals WHERE id=%s', (first['id'],)).fetchone()
    service.commit_chat_proposal(proposal_id=UUID(first['id']), expected_version=1,
                                 content_sha256=digest, target_scope='personal')
    assert _replace(env, prior) == dict(first, status='committed')


def test_competing_calls_only_one_wins(environment):
    prior = _seed(environment)

    def attempt(call):
        try:
            return _replace(environment, prior, call)['status']
        except ValueError as error:
            return str(error)

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(attempt, ['c1', 'c2'])) == ['SKILL_PROPOSAL_STALE', 'awaiting_confirmation']


def test_expired_predecessor_rejects_new_insert(environment):
    prior = _seed(environment)
    with environment.pool.connection(privileged=True) as conn:
        conn.execute('UPDATE skill_chat_proposals SET expires_at=now()')
    with pytest.raises(ValueError, match='STALE'):
        _replace(environment, prior)
    with environment.pool.connection(privileged=True) as conn:
        assert conn.execute('SELECT status FROM skill_chat_proposals').fetchall() == [('awaiting_confirmation',)]


def test_rolling_window_omits_unfinished_output():
    from tests.test_skill_chat_creation import admin_db
    db = admin_db()
    db.rows['messages'] = [
        dict(id=str(uuid4()), role='assistant', content='[]', status='pending'),
        dict(id=str(uuid4()), role='user', content='edit', status='completed'),
    ]
    refs = chat._source_message_refs(db, actor_id='actor-1', org_id='org-1',
                                     conversation_id='conversation-1', personal=True)
    assert [r['role'] for r in refs] == ['user']


def test_chain_preserves_selected_source_and_replays_first_link(environment):
    env = environment
    prior = _seed(env)
    source = uuid4()
    ref = dict(message_id=str(source), role='assistant', selected_by_user=True,
               content_sha256=chat.source_message_digest('selected'))
    with env.pool.connection(privileged=True) as conn:
        conn.execute("INSERT INTO messages VALUES(%s,%s,'assistant',%s)",
                     (source, env.conversation, Jsonb('selected')))
        preview, = conn.execute('SELECT content FROM skill_chat_proposals').fetchone()
        prior['content_sha256'] = chat.preview_digest(preview, [ref])
        conn.execute('UPDATE skill_chat_proposals SET content_sha256=%s,source_message_refs=%s',
                     (prior['content_sha256'], Jsonb([ref])))
    b = _replace(env, prior)
    mid = uuid4()
    with env.pool.connection(privileged=True) as conn:
        digest, refs = conn.execute('SELECT content_sha256,source_message_refs FROM skill_chat_proposals WHERE id=%s',
                                    (b['id'],)).fetchone()
        assert refs == [ref]
        conn.execute("INSERT INTO messages VALUES(%s,%s,'assistant',%s)",
                     (mid, env.conversation, Jsonb([{'type': 'skill_proposal', 'proposal_id': b['id']}])))
    link = dict(proposal_id=b['id'], version=1, content_sha256=digest, message_id=str(mid))
    c = _replace(env, link, 'third')
    assert c['id'] != b['id']
    assert _replace(env, prior) == dict(b, status='expired')
    with env.pool.connection(privileged=True) as conn:
        conn.execute('UPDATE messages SET content=%s WHERE id=%s', (Jsonb('changed'), source))
    with pytest.raises(ValueError, match='SOURCE_MESSAGE_CHANGED'):
        _replace(env, link, 'third')


def test_lost_selection_cannot_replay_as_independent(environment, monkeypatch):
    from tests.test_skill_chat_creation import admin_db
    env = environment
    prior = _seed(env)
    db = admin_db()
    db.pool = env.pool
    db.rows['conversations'].update(id=str(env.conversation), org_id=str(env.org), user_id=str(env.actor))
    monkeypatch.setattr(chat, 'current_dispatch_call_id', lambda: 'stable')
    args = dict(name='new', description='new description', body='new steps')
    kwargs = dict(actor_id=str(env.actor), conversation_id=str(env.conversation), org_id=str(env.org))
    linked = dict(args, supersedes_change_set_id=prior['proposal_id'])
    chat.create_proposal(db, env.config, **kwargs, arguments=linked, replacement=prior)
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        chat.create_proposal(db, env.config, **kwargs, arguments=args)
    rejected = chat.create_proposal(db, env.config, **kwargs, arguments=linked)
    assert rejected.status == "error" and rejected.metadata["submission_state"] == "not_dispatched"


def test_edit_target_is_pinned_and_published_once(environment):
    from services.skills.authoring_contracts import CreateSkill, DraftContent, TransitionDraft
    env = environment
    prior = _seed(env)
    service = env.service()
    package = service.create(CreateSkill(skill_key='edit-target', content=DraftContent(
        description='original', body='steps', catalog_metadata={'tool_scope': {'mode': 'none'}})))['package_id']
    published = service.transition(package, TransitionDraft(expected_version=1, action='publish_private'))
    revision, version = published['available_revision'], published['draft']['version']
    with env.pool.connection(privileged=True) as conn:
        conn.execute("""UPDATE skill_chat_proposals SET operation='update',target_scope='personal',
                     skill_key='edit-target',target_package_id=%s,target_revision=%s,target_draft_version=%s""",
                     (package, revision, version))
    with pytest.raises(ValueError, match='STALE'):
        _replace(env, prior)
    candidate = chat.ChatSkillCandidate(name='edit', description='new description', body='revised',
        supersedes_change_set_id=prior['proposal_id'], target_package_id=package,
        expected_target_revision=revision, expected_target_draft_version=version)

    incompatible = candidate.model_copy(update={'required_capabilities': ('platform.generate_image',)})
    with pytest.raises(ValueError, match='未覆盖'):
        replace_personal(env.service(org_id=env.org), str(env.conversation), incompatible,
                         prior, 'edit-call', [])

    def write():
        return replace_personal(env.service(org_id=env.org), str(env.conversation), candidate,
                                prior, 'edit-call', []).metadata['skill_chat_proposal']

    b = write()
    with env.pool.connection(privileged=True) as conn:
        digest, = conn.execute("SELECT content_sha256 FROM skill_chat_proposals WHERE id=%s", (b['id'],)).fetchone()
    env.service(org_id=env.org).commit_chat_proposal(proposal_id=UUID(b['id']), expected_version=1,
                                                    content_sha256=digest, target_scope='personal')
    assert write() == dict(b, status='committed')
    assert len(service.detail(package)['revisions']) == 2


@pytest.mark.parametrize('mode', ['unselected', 'missing', 'wrong', 'expired', 'transaction_error', 'lost_reply'])
async def test_skill_dispatch_distinguishes_selection_from_lost_reply(environment, monkeypatch, mode):
    from core import config
    from services.skills import chat_replacement
    from services.tools import runtime_context
    from tests.test_skill_chat_creation import admin_db
    from tests.tool_runtime_support import MockHandlerExecutor

    env = environment
    prior = _seed(env)
    db = admin_db()
    db.pool = env.pool
    db.rows['conversations'].update(id=str(env.conversation), org_id=str(env.org), user_id=str(env.actor))
    monkeypatch.setattr(config, 'get_settings', lambda: env.config)
    monkeypatch.setattr(runtime_context, '_check_identity', lambda *_args, **_kwargs: True)
    executor = MockHandlerExecutor(agent_domain='general', user_id=str(env.actor),
                                   org_id=str(env.org), conversation_id=str(env.conversation))
    executor.db = db
    executor._handlers['prepare_skill_draft'] = executor._prepare_skill_draft
    args = dict(name='new', description='new description', body='new steps')
    if mode != 'missing':
        args['supersedes_change_set_id'] = str(uuid4()) if mode == 'wrong' else prior['proposal_id']
    if mode != 'unselected':
        executor.skill_draft_source = {'replacement': prior}
    if mode == 'expired':
        with env.pool.connection(privileged=True) as conn:
            conn.execute('UPDATE skill_chat_proposals SET expires_at=now()')
    if mode == 'transaction_error':
        def fail_after_writes(*args):
            # Same text as a stale selection, but this is a transaction failure.
            raise ValueError('SKILL_PROPOSAL_STALE')

        monkeypatch.setattr(chat_replacement, '_result', fail_after_writes)
    if mode == 'lost_reply':
        submit = chat_replacement.replace_personal

        def interrupt_after_commit(*args, **kwargs):
            submit(*args, **kwargs)
            raise TimeoutError('lost reply')

        monkeypatch.setattr(chat_replacement, 'replace_personal', interrupt_after_commit)
    result = await executor.tool_runtime.execute('prepare_skill_draft', args, call_id='first')
    facts = result.business_facts()
    assert result.execution.handler_started and facts['dispatch'] == 'started', repr(result)
    with env.pool.connection(privileged=True) as conn:
        rows = conn.execute('SELECT status FROM skill_chat_proposals ORDER BY status').fetchall()
    if mode == 'transaction_error':
        assert rows == [('awaiting_confirmation',)]
        assert facts['business_status'] == 'unknown' and facts['submission_state'] == 'uncertain'
    elif mode == 'lost_reply':
        assert rows == [('awaiting_confirmation',), ('expired',)]
        assert facts['business_status'] == 'unknown' and facts['submission_state'] == 'uncertain'
    else:
        assert rows == [('awaiting_confirmation',)]
        assert facts['submission_state'] == 'not_dispatched' and facts['business_status'] == 'not_started'
        assert result.raw.error_message == result.raw.summary and '候选卡' in result.raw.summary
        assert result.raw.metadata == dict(submission_state='not_dispatched', accepted=False, retryable=False)
