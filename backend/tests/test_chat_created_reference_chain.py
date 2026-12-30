"""Chat proposal to real publication, activation, follow-up and synthetic image callback."""
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from PIL import Image
from psycopg.types.json import Jsonb

from core.config import get_settings
from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
from core.local_db import LocalDBClient
from services.adapters.types import StreamChunk, ToolCallDelta
from services.agent.agent_result import AgentResult
from services.agent.tool_executor import ToolExecutor
from services.file_executor import FileExecutor
from services.handlers.chat import execution_engine as engine
from services.handlers.chat_image_lifecycle import ChatImageLifecycle
from services.handlers.chat_image_request import freeze_image_request, verify_frozen_request
from services.handlers.chat_tool_result_mixin import ChatToolResultMixin
from services.skills.contracts import PackageCreate, revision_path
from services.task_execution.contracts import TaskState
from services.task_execution.image_binding import bind_image_call
from services.task_execution.image_continuation import advance_images
from services.task_execution.image_resources import create_resolver
from services.task_execution.reducer import digest as artifact_digest, reserve_operation, record_operation
from services.tools import ToolCall, build_legacy_catalog
from services.tools.catalog import build_capability_catalog
from tests.test_chat_image_lifecycle_postgres import isolated_db, accept, claim, worker_rpc
from tests.test_chat_input_facts import fresh_host, isolate_workflow_db
from tests.test_reference_followup_chain import exercise_reference_chain
from tests.test_scheduled_task_draft_delete_integration import postgres_socket  # noqa: F401
from tests.test_skill_chat_creation import FakeDb
from tests.test_skill_personal_postgres import environment  # noqa: F401
from tests.tool_runtime_support import sampled_attempt


@pytest.fixture(scope='module', autouse=True)
def socket_only():
    # Do not allow the optional external DSN of the shared lifecycle fixture.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv('CHAT_IMAGE_TEST_ADMIN_DSN', raising=False)
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize('profile, direct_pair', [
    (None, False), ('content-blocks-v1', False), ('content-blocks-v1', True),
])
async def test_create_select_and_deliver(monkeypatch, isolated_db, environment, request, profile, direct_pair):
    settings, skill, body = await _create_from_chat(monkeypatch, environment, profile)
    state, facts, raw_db = await _select_second(monkeypatch, environment, request, isolated_db,
                                                settings, skill, body, direct_pair)
    await _publish_and_verify(monkeypatch, raw_db, settings, facts, state)


SCOPE = ['generate_image', 'save_task_text', 'read_conversation_text', 'file_search']


@pytest.mark.asyncio
@pytest.mark.parametrize('profile', [None, 'content-blocks-v1'])
@pytest.mark.parametrize('markdown', ['invalid', 'repair', 'never', 'normal'])
async def test_restricted_skill(monkeypatch, isolated_db, environment, request, profile, markdown):
    settings, skill, body = await _create_from_chat(monkeypatch, environment, profile, restricted=True)
    assert set(skill.catalog_metadata.tool_scope.names) == set(SCOPE)
    state, facts, raw_db = await _select_second(monkeypatch, environment, request, isolated_db,
                                               settings, skill, body, True, markdown)
    await _publish_and_verify(monkeypatch, raw_db, settings, facts, state)


async def _create_from_chat(monkeypatch, environment, profile, restricted=False, *, evaluator=None):
    actor, conv = str(environment.actor), str(environment.conversation)
    with environment.pool.connection(privileged=True) as conn:
        conn.execute('UPDATE conversations SET org_id = NULL WHERE id = %s', (environment.conversation,))
    settings = get_settings().model_copy(update=dict(skill_chat_creation_enabled=True,
        skill_catalog_enabled=True, skill_runtime_enabled=True,
        skill_storage_root=environment.config.skill_storage_root,
        file_workspace_root=environment.config.file_workspace_root))
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    text = '创建一个根据商品图制作多套摄影方案的个人技能。'
    if evaluator:
        text = evaluator.creation_request
    r, p, h, q, row = fresh_host(text)
    if evaluator:
        evaluator.prepare(p)
    r.conversation_id = conv
    r.task_bootstrap = replace(r.task_bootstrap, actor_user_id=environment.actor,
        conversation_id=environment.conversation, execution_identity=r.task_bootstrap.execution_identity.model_copy(
            update={'workspace_owner_id': actor}))
    p.execution_context = replace(p.execution_context, actor_user_id=actor, workspace_owner_id=actor,
        conversation_id=conv, feature_flags={**p.execution_context.feature_flags, 'skill_chat_creation_enabled': True})
    q = replace(q, user_id=actor, conversation_id=conv)
    message_id = row['message_id']
    db = FakeDb(dict(users=dict(status='active'),
        conversations=dict(id=conv, user_id=actor, org_id=None, scope_type='user'),
        messages=[dict(id=message_id, role='user', status='completed',
                       content=[dict(type='text', text=text)])]))
    db.pool = environment.pool
    h.db = db
    executor = ToolExecutor(db, actor, conv, task_id=r.task_id)
    body = '保持商品原有色彩和几何结构，按用户指定数量设计不同场景。方案使用晨雾工作室风格。'
    args = dict(name='晨雾摄影' + uuid4().hex[:6], description='为商品图设计摄影方案。', body=body)
    if restricted:
        args['tool_scope'] = dict(mode='subset', names=SCOPE)
    if profile is not None:
        args['workflow_output_profile'] = profile
    service = environment.service()
    before = {c.package_id for c in service.repository.catalog_candidates()}
    tool = 'prepare_skill_draft'
    p.core_tools.append(build_legacy_catalog().require(tool).to_schema())
    p.stream_kwargs = {}
    monkeypatch.setattr(engine, 'prepare_chat_stream', AsyncMock(return_value=p))
    isolate_workflow_db(monkeypatch, q)
    previews = []

    async def model(**kwargs):
        assert tool in [entry['function']['name'] for entry in kwargs['tools']]
        assert text in str(kwargs['messages'])
        assert not previews
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=0, id='create', name=tool, arguments_delta=json.dumps(args))])

    async def dispatch(calls, *_args, **_kwargs):
        call, = calls
        name = call['name']
        assert name == tool or (evaluator and name == 'list_personal_skills_for_edit')
        result = await executor.tool_runtime.execute(name, json.loads(call['arguments']), call_id=call['id'])
        assert result.execution.status == 'succeeded', (result.decision.reason, result.error, result.exception)
        if name != tool:
            return [(call, result.raw, False, result.raw.summary)]
        ChatToolResultMixin._stage_change_set(h, result.raw.metadata)
        previews.extend(h._pending_change_set_blocks)
        return [(call, result.raw, False, result.raw.summary)]

    p.adapter.stream_chat = evaluator.stream("create") if evaluator else model
    h._execute_tool_calls.side_effect = dispatch
    await engine.execute_chat(handler=h, request=q, runtime=r)
    if not evaluator:
        h._execute_tool_calls.assert_awaited_once()
    if evaluator:
        args = evaluator.created
        body = args['body']
    preview, = previews
    assert preview['type'] == 'skill_proposal' and preview['title'] == args['name']
    assert {c.package_id for c in service.repository.catalog_candidates()} == before
    with environment.pool.connection(privileged=True) as conn:
        version, digest, status, refs = conn.execute(
            'SELECT version, content_sha256, status, source_message_refs FROM skill_chat_proposals WHERE id = %s',
            (UUID(preview['proposal_id']),)).fetchone()
    assert status == 'awaiting_confirmation' and refs[0]['message_id'] == message_id
    committed = service.commit_chat_proposal(proposal_id=UUID(preview['proposal_id']), expected_version=version,
        content_sha256=digest, target_scope='personal', allow_model_selection=False)
    assert committed['result']['status'] == 'published'
    skill, = [candidate for candidate in environment.service().repository.catalog_candidates()
              if candidate.package_id not in before]
    assert skill.package_id == UUID(committed['package_id'])
    if profile is not None:
        assert skill.catalog_metadata.task_stage.output_profile == profile
    package = PackageCreate(skill_key=skill.skill_key, source='chat', scope_kind='personal',
                            owner_user_id=environment.actor)
    stored = Path(settings.skill_storage_root) / revision_path(package, skill.revision)
    assert stored.read_text().endswith(body)

    return settings, skill, body


async def _select_second(monkeypatch, environment, request, isolated_db, settings, skill, body, direct_pair, markdown=None, *, evaluator=None):
    actor, conv = str(environment.actor), str(environment.conversation)
    facts = dict(dsn=isolated_db, user=actor, token=str(uuid4()))
    upload = FileExecutor(settings.file_workspace_root, actor, None).resolve_safe_path('bag.png')
    raw_db = LocalDBClient(psycopg.conninfo.make_conninfo(isolated_db, user='everydayai'), min_size=1, max_size=3)
    request.addfinalizer(raw_db.pool.close)
    scoped = ScopedDatabaseClient(raw_db, DatabaseScope(actor, None, DatabaseAccessKind.RUNTIME))
    if evaluator:
        upload.write_bytes(evaluator.image)
    else:
        Image.new('RGB', (64, 64), 'tan').save(upload)
    sha = hashlib.sha256(upload.read_bytes()).hexdigest()

    def attach(runtime, handler, request, original):
        facts['parent'] = runtime.task_id
        anchor = request.context_anchor
        with psycopg.connect(isolated_db) as conn:
            conn.execute("INSERT INTO users(id,credits) VALUES (%s,100)", (actor,))
            conn.execute("INSERT INTO conversations(id,user_id,context_revision) VALUES (%s,%s,%s)",
                         (conv, actor, anchor.base_revision))
            conn.execute("""INSERT INTO tasks(id,user_id,conversation_id,type,status,delivery_context,
                execution_token,turn_id,input_message_id,base_context_revision,request_params)
                VALUES (%s,%s,%s,'chat','running','{"actor":true}',%s,%s,%s,%s,'{}')""",
                (runtime.task_id, actor, conv, facts['token'], runtime.turn_id,
                 anchor.input_message_id, anchor.base_revision))

            for mid, revision, parts in (
                (original['message_id'], 1, [dict(type='text', text=evaluator.plan_request if evaluator else ('按参考图生成两个方案' if direct_pair else '按参考图给我一个方案')),
                                             dict(type='image', workspace_path=upload.name)]),
                (anchor.input_message_id, None, [dict(type='text', text='第二个方案生成图片')]),
            ):
                conn.execute('''INSERT INTO messages(id,conversation_id,role,content,status,context_revision)
                                VALUES (%s,%s,'user',%s,'completed',%s)''', (mid, conv, json.dumps(parts), revision))
        runtime.task_operation_store = SimpleNamespace(registry=build_capability_catalog())
        monkeypatch.setattr('services.task_execution.image_resources.create_resolver',
            lambda _handler, req, ctx: create_resolver(SimpleNamespace(db=scoped, _actor_runtime=runtime), req, ctx))

        async def submit(calls, *_args, **_kwargs):
            raw, = calls
            args = json.loads(raw['arguments'])
            if evaluator:
                evaluator.check_submission(args, original)
            else:
                assert args['references'] == [{**original, 'role': '原产品'}]
            parsed = ToolCall(raw['id'], raw['name'], args)
            current = runtime.task_execution_state
            bound = bind_image_call(current, parsed, runtime.task_operation_store.registry)
            owner = UUID(runtime.task_id)
            current, operation, _ = reserve_operation(current, expected_revision=current.revision,
                step_id=bound.step_id, capability='platform.generate_image', effect_key=bound.effect_key,
                effect_version=1, arguments=args, owner_task_id=owner, invocation_id=raw['id'])
            operation = operation.model_copy(update={'tool_name':'generate_image', 'owner_turn_id':UUID(runtime.turn_id)})
            current = TaskState.model_validate({**current.model_dump(), 'operations': (*current.operations[:-1], operation)})
            origin = dict(parent_task_id=runtime.task_id, actor_user_id=actor, workspace_owner_id=actor,
                org_id=None, context_scope='user', conversation_id=conv, turn_id=runtime.turn_id,
                input_message_id=anchor.input_message_id, base_context_revision=anchor.base_revision, tool_call_id=raw['id'])
            normalized, references, _ = await runtime.task_image_resource_resolver.prepare_request(
                args, current, raw['id'])
            assert references[0]['content_sha256'] == sha
            snapshot = freeze_image_request(normalized, references, origin=origin, max_requests=1, max_credits=100)
            verify_frozen_request(snapshot)
            receipt = accept(facts, snapshot)
            runtime.task_execution_state = record_operation(current, operation.id, owner_task_id=owner,
                status='accepted', receipt_ref='task:' + receipt['task_id'])
            result = AgentResult('隔离受理', metadata={'accepted': True, 'completed': False})
            return [(raw, result, False, '已受理')]
        handler._execute_tool_calls.side_effect = submit

    state = await exercise_reference_chain(monkeypatch, skill, body, True, 'automatic',
                                           published=environment, accept_image=attach, direct_pair=direct_pair, markdown=markdown, evaluator=evaluator)
    assert state.actor_user_id == environment.actor and state.conversation_id == environment.conversation
    if direct_pair and skill.catalog_metadata.task_stage and markdown not in {'never', 'invalid'}:
        from services.task_execution.content_objects import objects
        artifact, = objects(state)
        assert artifact.image_method.profile_id == 'content-blocks-v1'
        assert artifact.image_method.image_count == 2
    facts['draft_turn'] = 1 if direct_pair else 2
    facts['sha'] = sha
    return state, facts, raw_db


async def _publish_and_verify(monkeypatch, raw_db, settings, facts, state, *, evaluator=None):
    actor, conv = str(state.actor_user_id), str(state.conversation_id)
    isolated_db = facts['dsn']
    op, = state.operations
    assert op.status == 'accepted'
    task_id = op.receipt_ref.removeprefix('task:')
    claim(facts, task_id)
    with psycopg.connect(isolated_db) as conn:
        token, snapshot = conn.execute("""SELECT request_params->'_media_lifecycle_v1'->>'claim_token',
            request_params->'_media_request_v1' FROM tasks WHERE id=%s""", (task_id,)).fetchone()
    verify_frozen_request(snapshot)
    assert snapshot['references'][0]['content_sha256'] == facts['sha']
    if not evaluator:
        assert f"第{facts['draft_turn']}轮第2稿" in snapshot['prompt']
    assert worker_rpc(facts, 'mark_chat_image_dispatch', task_id, token)['outcome'] == 'dispatch'
    provider_id = await evaluator.submit(snapshot) if evaluator else 'isolated-image'
    assert worker_rpc(facts, 'bind_chat_image_submission', task_id, token, provider_id)['outcome'] == 'accepted'
    url = await evaluator.result(provider_id) if evaluator else 'https://invalid.test/generated/bag-2.png'
    outcome = worker_rpc(facts, 'record_chat_image_provider_result', task_id,
                         Jsonb(dict(status='success', image_urls=[url])))
    assert outcome['outcome'] == 'settling'
    ws = AsyncMock()
    monkeypatch.setattr('services.websocket_manager.ws_manager.send_to_task_or_user', ws)
    monkeypatch.setattr('api.deps.get_task_limit_service', AsyncMock(return_value=AsyncMock()))
    lifecycle = ChatImageLifecycle(raw_db, settings)
    try:
        task = await lifecycle.refresh(dict(id=task_id, user_id=actor, org_id=None))
        await lifecycle.publish(task, [dict(type='image', url=url)], 'completed')
    finally:
        await lifecycle.close()
    ws.assert_awaited_once()
    child_id, recipient, event = ws.await_args.args
    assert child_id == task_id and recipient == actor and event['conversation_id'] == conv
    with psycopg.connect(isolated_db) as conn:
        message_id, content, status, revision, params, pending = conn.execute("""
            SELECT m.id,m.content,m.status,m.context_revision,m.generation_params,
                t.request_params->'_media_lifecycle_v1'->'delivery_pending'
            FROM messages m JOIN tasks t ON m.id=t.assistant_message_id WHERE t.id=%s""",
            (task_id,)).fetchone()
    assert pending is False and status == 'completed'
    message = event['payload']['message']
    assert message['id'] == str(message_id) and message['content'] == json.loads(content)
    part, = message['content']
    assert part['task_id'] == task_id and part['url'] == url
    child = dict(operation_id=op.id, child_task_id=task_id, user_id=actor, org_id=None, conversation_id=conv,
        origin=snapshot['origin'], status='completed', phase='published', message_status=status,
        message_revision=revision, message_id=str(message_id), generation_task_id=params['task_id'],
        part=part, part_sha256=artifact_digest(part), message_content=content)
    updated, sources, failures = advance_images(state, [child], owner_task_id=uuid4(), base_revision=revision)
    assert not failures and updated.operations[0].status == 'completed'
    assert [source['message_id'] for source in sources] == [str(message_id)]


@pytest.mark.asyncio
async def test_session_rejects_second_declared_image_method(monkeypatch, environment):
    from services.skills.binding_repository import SkillBindingRepository
    from services.skills.coordination import CompositionConflict

    actor = str(environment.actor)
    repository = SkillBindingRepository(environment.pool, DatabaseScope(
        actor, None, DatabaseAccessKind.RUNTIME_ADMIN, request_id='isolated-binding'))
    created = [await _create_from_chat(monkeypatch, environment, 'content-blocks-v1') for _ in range(2)]
    first, second = [skill for _, skill, _ in created]
    first_id = repository.add_binding(environment.conversation, first)
    with pytest.raises(CompositionConflict, match='SKILL_WORKFLOW_CONFLICT') as rejected:
        repository.add_binding(environment.conversation, second)
    assert set(rejected.value.keys) == {first.skill_key, second.skill_key}
    remaining, = repository.bindings(environment.conversation)
    assert remaining['id'] == first_id and remaining['available']
