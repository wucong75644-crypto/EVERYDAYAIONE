"""Registered objects use the existing fenced save and followup transfer."""
import copy
from dataclasses import replace
from uuid import UUID
import psycopg
import pytest
from services.task_execution import content_objects as co
from services.task_execution.direct_loop import end_candidate
from services.task_execution.contracts import TaskState
from tests.test_content_objects import document, ref
from tests.test_model_directed_loop import case, execute
from tests.tool_runtime_support import IdentityDB
from tests.model_update_fixtures import call
from tests.test_task_execution_postgres import save
from tests.test_model_directed_dispatch_postgres import dispatch_db, controls_db
from tests.test_skill_composition_postgres import seed, connect
from tests.test_task_execution_followup_reuse_postgres import (followup_db,new_turn,adopt,continuation_db,native_result_db,children_db,operation_db,task_db,composition_db,ecom_db,isolated_db)

@pytest.fixture(scope='module')
def content_db(dispatch_db):
    root=__import__('pathlib').Path(__file__).parents[1]
    with psycopg.connect(dispatch_db) as c:
        for migration in ('347_agent_task_image_reconciliation','376_agent_task_image_method_handoff','377_agent_task_content_objects','378_agent_content_followup_groups','381_agent_media_confirmation_slots','382_agent_semantic_media_confirmations','384_agent_request_resolution','385_agent_saved_content_item_options','386_agent_request_execution_windows','387_agent_followup_window_receipts','388_agent_image_provenance','390_agent_content_block_records'):
            c.execute((root/f'migrations/{migration}.sql').read_text())
    yield dispatch_db
    with psycopg.connect(dispatch_db) as c:
        c.execute("DELETE FROM conversation_turn_checkpoints WHERE state ? '_task_execution'")
        c.execute('DELETE FROM agent_task_events');c.execute('DELETE FROM agent_task_states');c.execute('SET CONSTRAINTS ALL IMMEDIATE')
        for migration in ('390_agent_content_block_records','388_agent_image_provenance','387_agent_followup_window_receipts','386_agent_request_execution_windows','385_agent_saved_content_item_options','384_agent_request_resolution','382_agent_semantic_media_confirmations','381_agent_media_confirmation_slots','378_agent_content_followup_groups','377_agent_task_content_objects','376_agent_task_image_method_handoff','347_agent_task_image_reconciliation'):
            c.execute((root/f'migrations/rollback/{migration}_rollback.sql').read_text())

@pytest.mark.asyncio
@pytest.mark.parametrize('edit', ['body', 'options', 'titles'])
async def test_registered_object_survives_real_new_turn_and_patch_without_new_review(content_db,edit):
    from psycopg.types.json import Jsonb
    from services.task_execution.followup import FollowupRestart
    from services.task_execution.user_changes import restore
    from tests.test_content_objects import run_content_loop

    followup_db=content_db
    f=seed(followup_db)
    async def checkpoint(point,payload):
        with connect(f) as c:return save(c,f,payload,expected=payload.get('_task_execution_expected_revision',0))
    r,p,h,q=case(checkpoint)
    r.task_bootstrap=replace(r.task_bootstrap,task_id=UUID(f['task']),conversation_id=UUID(f['conv']),actor_user_id=UUID(f['user']),
        input_message_id=UUID(f['message']),execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id':f['user']}))
    r.task_id=f['task'];r.conversation_id=f['conv'];r.turn_id=f['turn']
    p.execution_context=replace(p.execution_context,actor_user_id=f['user'],workspace_owner_id=f['user'],conversation_id=f['conv'],task_id=f['task'])
    q=replace(q,user_id=f['user'],conversation_id=f['conv'],task_id=f['task']);p.content_controls_available=True
    await execute(r,p,h,q,[call(co.SAVE,{'document':document()},'first-document')])
    original=co.catalog(r.task_execution_state)[0]
    # The actual end-of-turn reducer closes saved work before the next user turn.
    before=r.task_execution_state
    closed=end_candidate(before)
    cp=copy.deepcopy(r.checkpoint_base);cp['_task_execution']=closed.model_dump(mode='json')
    cp['_task_execution_expected_revision']=before.revision
    with connect(f) as c:assert save(c,f,cp,expected=before.revision)['outcome']=='saved'
    user_request = '继续原任务，修改第二条'
    old,new,source,_,_=new_turn(followup_db,old=f,text=user_request)
    assert co.catalog(TaskState.model_validate(source['state']))==[original]
    async def next_checkpoint(point,payload):
        with connect(new) as c:
            if '_task_execution' in payload:
                return save(c,new,payload,expected=payload['_task_execution_expected_revision'])
            return c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (new['task'],new['token'],point.value,Jsonb({**payload,'safe_point':point.value}))).fetchone()[0]
    def revision_runtime():
        actor, prepared, handler, request = case(next_checkpoint)
        actor.task_bootstrap=replace(r.task_bootstrap,task_id=UUID(new['task']),input_message_id=UUID(new['message']))
        actor.task_id,actor.conversation_id,actor.turn_id=new['task'],new['conv'],new['turn']
        prepared.execution_context=replace(p.execution_context,task_id=new['task'])
        prepared.messages=[{'role':'user','content':user_request}]
        prepared.content_controls_available=True
        return actor, prepared, handler, replace(q,task_id=new['task'])

    async def transfer(candidate, observation, payload):
        assert observation == {'relation':'amend','evidence':[user_request]}
        with connect(new) as c:
            return adopt(c,new,candidate,observation,payload)

    r2,p2,h2,q2=revision_runtime()
    r2.task_followup_candidate=source
    r2.task_followup_adopt=transfer
    selection = {'artifact_id': original['artifact_id'], 'item_index': 2}
    original_item=co.load(TaskState.model_validate(source['state']),ref(original,2))[2]
    patch_item = ({'body':'修订正文\n修订后的完整限制'} if edit=='body' else
                  {'options':{'aspect_ratio':'3:4','resolution':'2K'}} if edit=='options' else
                  {'clear_title':True})
    changes = {'base': selection, 'updates':[{'item_index':2,'item':patch_item}]}
    # Read through the real control and persist its receipt before adoption.
    from unittest.mock import patch
    h2.db = None
    with patch('services.handlers.chat.content_tools.check_source_scope'):
        await execute(r2,p2,h2,q2,[call('read_conversation_text', {'content_source': selection}, 'read-before-adopt')])
    with pytest.raises(FollowupRestart):
        await execute(r2,p2,h2,q2,[call(co.SAVE,changes,'second-revision')])
    with connect(new) as c:
        checkpoint = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                               (new['task'],)).fetchone()[0]
        assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(old['task'],)).fetchone()[0])==new['task']
        assert c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(new['task'],)).fetchone()[0]==0
    state=TaskState.model_validate(checkpoint['_task_execution'])
    assert co.catalog(state)==[original]
    r2,p2,h2,q2=revision_runtime()
    r2.task_execution_state=state;r2.committed_task_execution_revision=state.revision
    r2.checkpoint_base=checkpoint;p2.messages=copy.deepcopy(checkpoint['messages'])
    r2.task_user_changes=restore(checkpoint,root_task_id=old['task'],owner_task_id=new['task'])
    r2._steer_messages.extend(item.message for item in r2.task_user_changes.items if not item.delivered)

    async def unexpected_model(**kwargs):
        raise AssertionError('The original revision was selected before the owner transfer')
        yield
    _, blocks, _ = await run_content_loop(r2,p2,h2,q2,unexpected_model)
    displayed, = [part for part in blocks if part['type']=='text']
    assert displayed['content_delivery_final']
    updated=co.catalog(r2.task_execution_state)[0]
    assert updated['revision']==2
    revised=co.load(r2.task_execution_state,ref(updated,2))[2]
    for index in (1,3):
        assert co.load(r2.task_execution_state,ref(updated,index))[2]==co.load(state,ref(original,index))[2]
    if edit in {'options','titles'}:
        assert revised.body==original_item.body and revised.blocks==original_item.blocks
    if edit=='options':
        assert revised.options['aspect_ratio']=='3:4' and revised.options['resolution']=='2K'
        actual,_=co.compile_input(r2.task_execution_state,'generate_image',{},ref(updated,2))
        assert actual['prompt']==original_item.body
        assert actual['aspect_ratio']=='3:4' and actual['resolution']=='2K'
    if edit=='titles':
        assert revised.title is None and revised.id==original_item.id
    assert co.load(r2.task_execution_state,ref(updated,2))[2].materials==co.load(state,ref(original,2))[2].materials
    with connect(new) as c:
        raw=r2.task_execution_state.model_dump(mode='json')
        assert c.execute('SELECT agent_task_direct_records_valid(%s)',(Jsonb(raw),)).fetchone()[0]
        forged=copy.deepcopy(raw);forged['steps'][0]['capability']='platform.erp_execute'
        assert not c.execute('SELECT agent_task_direct_records_valid(%s)',(Jsonb(forged),)).fetchone()[0]
        forged=copy.deepcopy(raw);forged['artifacts'][0]['validations']=['artifact.exists']
        assert not c.execute('SELECT agent_task_direct_records_valid(%s)',(Jsonb(forged),)).fetchone()[0]
    h._execute_tool_calls.assert_not_awaited();h2._execute_tool_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_revised_size_approval_keeps_the_real_database_confirmation_contract(content_db):
    import hashlib
    from psycopg.types.json import Jsonb
    from tests.semantic_fixtures import semantic_request
    r, p, h, q = case()
    p.content_controls_available = True
    draft = document()
    draft['items'][2]['options']['aspect_ratio'] = '3:4'
    await execute(r, p, h, q, [call(co.SAVE, {'document': draft,
        'confirmation': {'tool': 'generate_image', 'wait_all': True}}, 'waiting')])
    old, = co.catalog(r.task_execution_state)
    q = semantic_request(q, 'execute_saved', size={'aspect_ratio': '1:1'}, media={
        'tool': 'generate_image', 'approved': [3], 'artifact_id': old['artifact_id'],
        'revision': old['revision'], 'confirmation_only': False})
    message = '第三个方案改成正方形，再帮我出一张图。'
    event = {'event_id': 'current-event', 'owner_task_id': str(r.task_id),
        'message': message, 'message_sha256': hashlib.sha256(message.encode()).hexdigest(), 'delivered': True}
    r.checkpoint_base['_task_user_changes'] = {'items': [event]}
    r.checkpoint_base['_media_decisions_v1'] = {'version': 1, 'items': [{
        'event_id': event['event_id'], 'owner_task_id': event['owner_task_id'],
        'message_sha256': event['message_sha256'], 'artifact_id': old['artifact_id'],
        'object_key': old['object_key'], 'revision': old['revision'],
        'tool': 'generate_image', 'approved_items': [3]}]}
    from tests.semantic_fixtures import observed_revision
    observed_revision(r, q, old, [3])
    await execute(r, p, h, q, [call(co.SAVE, {'base': ref(old, 3), 'updates': [
        {'item_index': 3, 'item': {'body': '正方形画布，其他图案与结构保持原样。',
            'options': {**draft['items'][2]['options'], 'aspect_ratio': '1:1'}}}],
        'continue_execution': True}, 'approved-revision')])
    assert __import__('json').loads(p.messages[-1]['content'])['ok'] is True
    with psycopg.connect(content_db) as db:
        state = r.task_execution_state.model_dump(mode='json')
        assert db.execute('SELECT agent_media_decision_items(%s,%s,%s)',
            (Jsonb(state), Jsonb(r.checkpoint_base), event['event_id'])).fetchone()[0] == [3]
        forged = copy.deepcopy(r.checkpoint_base)
        forged['_media_decisions_v1']['items'][0]['revision'] = old['revision']
        assert db.execute('SELECT agent_media_decision_items(%s,%s,%s)',
            (Jsonb(state), Jsonb(forged), event['event_id'])).fetchone()[0] == []


@pytest.mark.asyncio
async def test_older_catalog_exposes_each_actual_item_specification(content_db):
    async def publish(turn, draft):
        r, p, h, q = case()
        b = r.task_bootstrap
        r.task_bootstrap = replace(b, task_id=UUID(turn['task']), conversation_id=UUID(turn['conv']),
            actor_user_id=UUID(turn['user']), input_message_id=UUID(turn['message']),
            execution_identity=b.execution_identity.model_copy(update={'workspace_owner_id': turn['user']}))
        r.task_id, r.turn_id, r.conversation_id = turn['task'], turn['turn'], turn['conv']
        p.content_controls_available = True
        await execute(r, p, h, q, [call(co.SAVE, {'document': draft}, 'catalog-draft')])
        with connect(turn) as connection:
            assert save(connection, turn, r.checkpoint_base, expected=0)['outcome'] == 'saved'
        return co.catalog(r.task_execution_state)[0]

    first = seed(content_db)
    draft = document()
    draft['items'][2]['options'] = {'aspect_ratio': 'auto', 'resolution': '2K', 'output_format': 'png'}
    old = await publish(first, draft)
    _, second, _, _, _ = new_turn(content_db, old=first, text='另外写一份新方案')
    await publish(second, document())
    _, third, _, _, _ = new_turn(content_db, old=second, text='把最早那份第三个方案改成正方形再出图')
    with connect(third) as connection:
        history = connection.execute('SELECT read_agent_task_followup(%s,%s)',
            (third['task'], third['token'])).fetchone()[0]
    group = next(g for g in history['other_groups'] if g['artifact_id'] == old['artifact_id'])
    assert [item['options'] for item in group['items']] == [item['options'] for item in draft['items']]
    assert all(item['has_bound_inputs'] for item in group['items'])


@pytest.mark.asyncio
async def test_direct_content_selection_adopts_saved_task_before_business_dispatch(content_db):
    from psycopg.types.json import Jsonb
    from services.task_execution.followup import FollowupRestart

    source_turn = seed(content_db)
    r, p, h, q = case()
    old_task = source_turn['task']
    b = r.task_bootstrap
    b = replace(b, task_id=UUID(old_task), conversation_id=UUID(source_turn['conv']),
                actor_user_id=UUID(source_turn['user']), input_message_id=UUID(source_turn['message']),
                execution_identity=b.execution_identity.model_copy(update={'workspace_owner_id': source_turn['user']}))
    r.task_bootstrap = b
    r.task_id, r.turn_id, r.conversation_id = old_task, source_turn['turn'], source_turn['conv']
    p.content_controls_available = True
    await execute(r, p, h, q, [call(co.SAVE, {'document': document()}, 'registered')])
    original = r.task_execution_state
    row, = co.catalog(original)
    with connect(source_turn) as connection:
        assert save(connection, source_turn, r.checkpoint_base, expected=0)['outcome'] == 'saved'

    text = '把上一份方案的第一条生成图片'
    _, new, source, _, _ = new_turn(content_db, old=source_turn, text=text)

    async def checkpoint(point, payload):
        with connect(new) as connection:
            return connection.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (new['task'], new['token'], point.value,
                 Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]

    runtime, prepared, handler, request = case(checkpoint)
    runtime.task_id, runtime.turn_id, runtime.conversation_id = new['task'], new['turn'], new['conv']
    runtime.task_bootstrap = replace(b, task_id=UUID(new['task']), input_message_id=UUID(new['message']))
    runtime.task_followup_candidate = source
    prepared.content_controls_available = True
    prepared.messages = [{'role': 'user', 'content': text}]
    prepared.execution_context = replace(prepared.execution_context, task_id=new['task'],
        conversation_id=new['conv'], actor_user_id=new['user'], workspace_owner_id=new['user'])

    async def transfer(selected, observation, payload):
        assert selected == source
        assert observation == {'relation': 'continue', 'evidence': [text]}
        with connect(new) as connection:
            return adopt(connection, new, selected, observation, payload)

    runtime.task_followup_adopt = transfer
    with pytest.raises(FollowupRestart):
        await execute(runtime, prepared, handler, request, [
            call('generate_image', {'content_source': ref(row)}, 'select-saved-first'),
        ])
    handler._execute_tool_calls.assert_not_awaited()
    with connect(new) as connection:
        saved = connection.execute(
            'SELECT owner_task_id, state FROM agent_task_states WHERE root_task_id=%s',
            (old_task,)).fetchone()
        assert str(saved[0]) == new['task']
        assert connection.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',
                                  (new['task'],)).fetchone()[0] == 0
    recovered = TaskState.model_validate(saved[1])
    assert recovered.root_task_id == original.root_task_id and recovered.artifacts == original.artifacts
    assert co.compile_input(recovered, 'generate_image', {}, ref(row))[0]['prompt'] == document()['items'][0]['body']


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', [
    'text-to-image', 'image-to-image', 'inline-text-to-image', 'inline-image-to-image', 'inline-first-turn-upload',
    'inline-unsubmitted-request', 'inline-unsubmitted-request-resume-before-reserve', 'inline-unsubmitted-request-resume-after-acceptance',
    'inline-edit-selected-output', 'inline-edit-latest-output', 'inline-edit-selected-legacy', 'inline-edit-reload-source',
    'inline-edit-resume-before-reserve', 'inline-edit-resume-after-acceptance',
    'inline-edit-previous-output', 'inline-edit-previous-resume-before-reserve', 'inline-edit-previous-resume-after-acceptance',
    'inline-edit-previous-mixed', 'inline-edit-previous-explicit',
    'inline-edit-previous-mixed-resume-before-reserve', 'inline-edit-previous-mixed-resume-after-acceptance',
    'inline-image-to-image-multi', 'inline-image-to-image-multi-second-base',
    'inline-repair-then-image', 'inline-resume-before-reserve', 'inline-resume-after-acceptance',
    'recorded-first', 'recorded-fifth', 'recorded-sixth-size', 'recorded-write-once', 'recorded-retired',
    'recorded-third-output', 'new-third-output', 'new-regeneration-output', 'recorded-quoted-output',
    'recorded-third-history', 'new-third-history',
])
async def test_chat_executes_from_registration_to_page_receipt(content_db, monkeypatch, tmp_path, scenario):
    from unittest.mock import AsyncMock

    import asyncio
    import base64
    import hashlib
    import json
    import os
    import re
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4
    import httpx
    from PIL import Image
    from psycopg.types.json import Jsonb

    from core.config import get_settings
    from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
    from core.local_db import LocalDBClient
    from schemas.message import ImagePart, TextPart
    from services.adapters.kie.client import KieClient
    from services.adapters.kie.image_adapter import KieImageAdapter
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.file_executor import FileExecutor
    from services.handlers.chat_image_lifecycle import ChatImageLifecycle
    from services.handlers.chat_image_request import REQUEST_KEY, ChatImageNotAcceptedError
    from services.handlers.image_handler import ImageHandler
    from services.media_tool_executor import MediaToolMixin
    from services.task_execution.direct_loop import restore_plan
    from services.task_execution.followup import FollowupRestart
    from services.task_execution.image_resources import create_resolver
    from services.task_execution.user_changes import restore as restore_changes
    from services.tools import ToolCall, ToolResult
    from services.tools.catalog import build_tool_catalog
    from services.tools.dispatcher import _dispatch_call_id
    from services.tools.policy import ToolPolicy
    from tests.test_content_objects import model_content_output, run_content_loop
    from tests.test_task_execution_operations_postgres import typed_store

    f = seed(content_db)
    settings = get_settings().model_copy(update={
        'file_workspace_root': str(tmp_path), 'chat_image_async_enabled': True,
        'agent_task_execution_enabled': True,
    })
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    ws = AsyncMock()
    monkeypatch.setattr('services.websocket_manager.ws_manager.send_to_task_or_user', ws)
    limiter = SimpleNamespace(acquire_image_slot=AsyncMock(), release=AsyncMock())
    monkeypatch.setattr('api.deps.get_task_limit_service', AsyncMock(return_value=limiter))
    monkeypatch.setattr(FileExecutor, 'get_cdn_url', lambda self, path: 'https://local.invalid/' + path)

    inline = scenario.startswith('inline-')
    request_followup = scenario.startswith('inline-unsubmitted-request')
    image_repair = scenario == 'inline-repair-then-image'
    multi_edit = scenario.startswith('inline-image-to-image-multi')
    second_base = scenario.endswith('-second-base')
    before_reserve = scenario.endswith('-resume-before-reserve')
    after_acceptance = scenario.endswith('-resume-after-acceptance')
    interrupted = before_reserve or after_acceptance
    crashed = False
    edit_selected = scenario.startswith('inline-edit-')
    previous_edit = scenario.startswith('inline-edit-previous')
    edit_latest = scenario == 'inline-edit-latest-output' or previous_edit
    bad_edit_source = scenario == 'inline-edit-reload-source'
    flat_edit = edit_selected and scenario != 'inline-edit-selected-legacy' and not previous_edit
    if not flat_edit:
        monkeypatch.setattr(settings, 'chat_single_image_edit_enabled', False)
    with_original = edit_selected or request_followup or (scenario not in {'text-to-image', 'inline-text-to-image'} and not interrupted)
    recorded = scenario.startswith('recorded-')
    history_import = scenario.endswith('-history')
    recorded_output = scenario in {'recorded-third-output', 'recorded-third-history'}
    regeneration = scenario == 'new-regeneration-output'
    tool_omission = regeneration or scenario == 'new-third-output'
    new_output = scenario in {'new-third-output', 'new-third-history'} or regeneration
    quoted = scenario == 'recorded-quoted-output'
    automatic_output = recorded_output or new_output or quoted
    followup = recorded or automatic_output
    sixth = scenario == 'recorded-sixth-size'
    first_upload = scenario == 'inline-first-turn-upload'
    repairs_arguments = image_repair or (edit_selected and not flat_edit and not previous_edit) or bad_edit_source
    fifth = scenario == 'recorded-fifth'
    write_once = scenario == 'recorded-write-once'
    retired = scenario == 'recorded-retired'
    item_index = 3 if recorded_output or new_output else 2 if write_once else 6 if sixth else 5 if fifth else 1
    body = '  纸品封面，保留细纹理。\n避免改变装订孔及商标。  '
    synthetic_original = scenario in {'image-to-image', 'inline-image-to-image', 'inline-first-turn-upload'} or image_repair or sixth or edit_selected or multi_edit or request_followup
    ratio = 'auto' if inline and not with_original or edit_selected and not previous_edit else '3:4' if synthetic_original or new_output else '1:1'
    resolution = '4K' if edit_latest else '2K' if new_output or edit_selected else '1K'
    question = '参考这张原图修改封面，只生成一张' if with_original else '帮我直接生成一张纸品封面图'
    if scenario.startswith('inline-image-to-image') or image_repair or request_followup:
        question += '，输出比例3:4。'
    if first_upload:
        question = '这个是图片。你用你写的提示词帮我生成新的图片'
    if edit_selected:
        target = '刚生成的那张图' if edit_latest or not flat_edit else '生成过的第一张图'
        question = f'把你{target}的桌面颜色再调浅一点，福字主体不动，比例你定。直接生成一张。'
    if previous_edit:
        question = '再换成浅灰色。'
    first_document = None
    first_arguments = None
    if quoted:
        path, archive = os.getenv('CHAT_IMAGE_REFERENCE_INCIDENT'), os.getenv('CHAT_THIRD_PLAN_RECORD')
        if not path or not archive:
            pytest.skip('Private numbered reply and local product image required')
        author, reply = [json.loads(line) for line in Path(path).read_text().splitlines()]
        question = author['content'][0]['text']
        first_output = reply['content'][0]['text']
        later_question = '第一个方案帮我做成图片'
        # Expected results only. The unmodified reply is streamed below.
        output_items = [{'body': line[2:]} for line in first_output.splitlines() if line.startswith('> ')]
        assert len(output_items) == 4
        body = output_items[item_index-1]['body']
        archived = json.loads((Path(archive) / 'record.json').read_text())
        image = json.loads(archived['messages'][0]['content'])[1]
        assert image['name'] == author['content'][1]['name']
        original = (Path(archive) / 'original.png').read_bytes()
    elif recorded_output:
        evidence = os.getenv('CHAT_THIRD_PLAN_RECORD')
        if not evidence:
            pytest.skip('Private third-plan conversation and original image required')
        capture = Path(evidence)
        source_message, displayed, followup_message, failed = json.loads((capture / 'record.json').read_text())['messages']
        question = json.loads(source_message['content'])[0]['text']
        later_question = json.loads(followup_message['content'])[0]['text']
        visible = next(p['text'] for p in json.loads(displayed['content']) if p['type'] == 'text')
        # Fixture only: feed the old prose using the new explicit output boundaries.
        captures = list(re.finditer(r'^\*\*(新品 \d+[^\n]+)\*\*\n+\x60\x60\x60text\n(.*?)\n\x60\x60\x60', visible, re.S | re.M))
        assert len(captures) == 5
        output_items = [{'title': match[1], 'display_prefix': f'**{match[1]}**', 'body': match[2]} for match in captures]
        first_output = model_content_output('新品提示词', output_items, introduction=visible[:captures[0].start()].rstrip())
        body = output_items[2]['body']
        checkpoint = json.loads((capture / 'state.json').read_text())['checkpoints'][1]['state']
        original_artifact = json.loads(checkpoint['_task_execution']['artifacts'][0]['inline_text'])
        assert body == original_artifact['document']['items'][0]['body']
        assert original_artifact['document']['items'][0]['options']['aspect_ratio'] == ratio
        assert 'CONTENT_ARGUMENT_CONFLICT' in failed['content']
        original = (capture / 'original.png').read_bytes()
        if history_import:
            first_output = visible
            first_line = visible.count('\n', 0, captures[2].start(2)) + 1
            last_line = visible.count('\n', 0, captures[2].end(2)) + 1
            body += '\n'
    elif new_output:
        question = '参考上传图写五套产品封面提示词。每条输出比例为3:4，输出分辨率为2K。'
        later_question = ('第三个方案 你不能再帮我生成一次？' if regeneration else '用第三条和原图生成一张图片。')
        body = '  保留纸品的标识和边缘。\n输出比例：3:4\n输出分辨率：2K\n不要添加水印。  '
        output_items = [{'title': f'封面方向{i}', 'body': body if i == 3 else f'第{i}套独立正文。'} for i in range(1, 6)]
        first_output = model_content_output('五套封面', output_items)
        if history_import:
            # Keep exercising legacy manual-range import. Numbered prose is
            # now registered automatically; the real-failure test covers it.
            first_output = '\n\n'.join(f"### 封面方向{'甲乙丙丁戊'[i]}\n\n{item['body']}"
                                       for i, item in enumerate(output_items))
            start = first_output.index(body)
            first_line = first_output.count('\n', 0, start) + 1
            last_line = first_output.count('\n', 0, start + len(body)) + 1
            body += '\n'
        from io import BytesIO
        fixture = BytesIO()
        Image.new('RGB', (1024, 1024), 'white').save(fixture, format='PNG')
        original = fixture.getvalue()
    elif write_once:
        evidence = os.getenv('CHAT_CONTENT_ONE_SAVE_DIR')
        if not evidence:
            pytest.skip('Private latest prompt request required')
        record = json.loads((Path(evidence) / 'latest-record.json').read_text())
        exact = json.loads((Path(evidence) / 'first-attempt.json').read_text())
        assert record['verified_latest'] and [entry['ok'] for entry in record['saves']] == [False, False, True]
        first_arguments = exact['first_arguments']
        first_document = co.SaveContent.model_validate_json(first_arguments).document.model_dump(mode='json', exclude_unset=True)
        assert first_document == record['saves'][0]['document']
        assert all(set(item) == {'title', 'body'} for item in first_document['items'])
        question = record['question'][0]['text']
        later_question = '用这张原图把第二条提示词做成一张图片'
        body = first_document['items'][1]['body']
    elif retired:
        path = os.getenv('CHAT_CONTENT_RETIRED_SKILL_RECORD')
        if not path:
            pytest.skip('Private online orchestration failure required')
        record = json.loads(Path(path).read_text())
        execution, writing = record['tasks']
        assert record['observed_task_id'] == execution['id'] and record['child_count'] == 0
        execution_checkpoint = execution['cp'].get('payload') or execution['cp']
        writing_checkpoint = writing['cp'].get('payload') or writing['cp']
        failed_call = next(c['function'] for m in execution_checkpoint['messages'] for c in m.get('tool_calls') or []
                           if c['function']['name'] == 'generate_image')
        submitted = json.loads(failed_call['arguments'])['content_source']
        artifact = next(a for a in writing_checkpoint['_task_execution']['artifacts'] if a['id'] == submitted['artifact_id'])
        first_document = json.loads(artifact['inline_text'])['document']
        item_index = submitted['item_index']
        body = first_document['items'][item_index-1]['body']
        assert submitted['sha256'] == hashlib.sha256(body.encode()).hexdigest()
        assert submitted['sha256'] != artifact['sha256']
        def first_text(turn):
            parts = json.loads(turn['question']) if isinstance(turn['question'],str) else turn['question']
            return next(part['text'] for part in parts if part['type'] == 'text')
        question, later_question = first_text(writing), first_text(execution)
    elif sixth:
        question = '参考这张商品图，写六套图片提示词。'
        later_question = '第六个方案帮我做成图片'
        body = '保留产品结构。画布尺寸保持1024×1024像素。输出比例1:1。'
        first_document = {'title': '六套封面', 'items': [
            {'title': f'第{i}个方案', 'body': body if i == 6 else f'方案{i}正文',
             'options': {'width': 1024, 'height': 1024, 'aspect_ratio': '1:1'},
             'materials': []}
            for i in range(1, 7)]}
    elif recorded:
        path = os.getenv('CHAT_CONTENT_TWO_SKILL_FAILURES')
        if not path:
            pytest.skip('Private failure records required')
        history = json.loads(Path(path).read_text())['conversations']
        conversation = next(c for c in history if bool(c['states']) != fifth)
        followup, original_task = conversation['tasks']
        def input_text(task):
            parts = task['question'] if isinstance(task['question'], list) else json.loads(task['question'])
            return next(part['text'] for part in parts if part['type'] == 'text')
        question, later_question = input_text(original_task), input_text(followup)
        model_calls = [c['function']['arguments'] for m in original_task['checkpoint']['messages']
                       for c in m.get('tool_calls') or () if c['function']['name'] == co.SAVE]
        if fifth:
            first_document = json.loads(json.loads(model_calls[1])['document'])
        else:
            first_document = json.loads(model_calls[0])['document']
        body = first_document['items'][item_index-1]['body']
    parts = [TextPart(text=question)]
    materials = []
    input_sha = None
    file_path = 'original/product.png'
    if with_original:
        source_name = 'product.png'
        if synthetic_original:
            from io import BytesIO
            fixture = BytesIO()
            Image.new('RGB', (739, 981) if first_upload or sixth or edit_selected else (1254, 1254), 'white').save(fixture, format='PNG')
            original = fixture.getvalue()
        elif not automatic_output:
            evidence = os.getenv('REAL_INPUT_RETEST_DIR') if fifth or write_once else os.getenv('CHAT_CONTENT_DUPLICATE_RECORD')
            if not evidence:
                pytest.skip('Original image for private replay is unavailable')
            if fifth or write_once:
                originals = json.loads((Path(evidence) / 'live-originals.json').read_text())['originals']
                source = next(asset for asset in originals if 'IMG_20261110_131009_f527d6_001.png' in asset['workspace_path'])
            else:
                source = json.loads(Path(evidence).read_text())['original']
            original = base64.b64decode(source['raw_b64'])
            source_name = Path(source.get('workspace_path', file_path)).name
        input_sha = hashlib.sha256(original).hexdigest()
        if write_once:
            assert source['workspace_path'] == record['attachment']['workspace_path']
            assert input_sha == exact['original_sha256']
        original_path = FileExecutor(str(tmp_path), f['user'], None).resolve_safe_path(file_path)
        original_path.parent.mkdir(parents=True)
        original_path.write_bytes(original)
        parts.append(ImagePart(url='https://local.invalid/'+file_path, workspace_path=file_path, name=source_name))
        materials.append({'usage':'input', 'role':'原图', 'reference':{'message_id':f['message'], 'content_index':1}})
    if multi_edit:
        style_path = '上传/style.png'
        style_original = FileExecutor(str(tmp_path), f['user'], None).resolve_safe_path(style_path)
        style_original.parent.mkdir(parents=True, exist_ok=True)
        style_original.write_bytes(original)
        parts.append(ImagePart(url='https://local.invalid/' + style_path, workspace_path=style_path, name='style.png'))
        materials.append({'usage': 'input', 'role': '配色与风格参考',
                          'reference': {'message_id': f['message'], 'content_index': 2}})
    original_message = f['message']
    with psycopg.connect(content_db) as connection:
        initial_credits, = connection.execute('SELECT credits FROM users WHERE id=%s',
                                             (f['user'],)).fetchone()
        connection.execute("UPDATE messages SET status='completed', context_revision=0, turn_id=%s, content=%s WHERE id=%s",
            (f['turn'], json.dumps([p.model_dump(mode='json', exclude_none=True) for p in parts]), f['message']))
        if request_followup:
            original_message, source_task = str(uuid4()), str(uuid4())
            connection.execute("INSERT INTO messages(id,conversation_id,role,content,status,context_revision) VALUES(%s,%s,'user',%s,'completed',1)",
                (original_message, f['conv'], json.dumps([part.model_dump(mode='json', exclude_none=True) for part in parts])))
            connection.execute("INSERT INTO tasks(id,user_id,conversation_id,type,status,input_message_id,execution_mode,request_params) VALUES(%s,%s,%s,'chat','completed',%s,'serial',%s)",
                (source_task, f['user'], f['conv'], original_message, Jsonb({'_ecom_workflow': {'intent': 'generate'}})))
            connection.execute("UPDATE tasks SET queue_sequence=nextval('task_queue_sequence_seq'),base_context_revision=2 WHERE id=%s", (f['task'],))
            connection.execute("UPDATE conversations SET scope_type='user',context_revision=2 WHERE id=%s", (f['conv'],))
            parts = [TextPart(text='没问题，开始生成吧')]
            connection.execute("UPDATE messages SET content=%s,context_revision=2 WHERE id=%s", (json.dumps([part.model_dump(mode='json') for part in parts]), f['message']))
            for material in materials:
                material['reference']['message_id'] = original_message
        if edit_selected:
            generated_messages = [str(uuid4()), str(uuid4())]
            for revision, (message, tier) in enumerate(zip(generated_messages, ('2K', '4K'))):
                image_task = str(uuid4())
                result_part = {'type': 'image', 'workspace_path': file_path,
                               'url': 'https://local.invalid/' + file_path, 'task_id': image_task}
                facts = {'task_id': image_task, 'size_requirement': {'resolution': tier, 'aspect_ratio': '3:4'}}
                connection.execute(
                    "INSERT INTO messages(id,conversation_id,role,content,status,context_revision,generation_params) "
                    "VALUES (%s,%s,'assistant',%s,'completed',%s,%s)",
                    (message, f['conv'], json.dumps([result_part]), revision, Jsonb(facts)))
            connection.execute("UPDATE messages SET content=%s, context_revision=2 WHERE id=%s",
                               (json.dumps([parts[0].model_dump()]), f['message']))
            connection.execute("UPDATE tasks SET base_context_revision=1 WHERE id=%s", (f['task'],))
            parts = [parts[0]]
            materials[0]['reference'] = {'message_id': generated_messages[int(edit_latest)], 'content_index': 0}

    class RestartTest(Exception):
        pass

    async def checkpoint(point, payload):
        nonlocal crashed
        with connect(f) as connection:
            if '_task_execution' in payload:
                result = save(connection, f, payload, expected=payload['_task_execution_expected_revision'])
            else:
                result = connection.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                    (f['task'], f['token'], point.value, Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]
        if before_reserve and payload.get('_inline_media_action') and not crashed:
            assert result['outcome'] == 'saved' and not payload['_task_execution']['operations']
            crashed = True
            raise RestartTest
        return result

    def runtime_case(request_parts, intent=None):
        r, p, h, q = case(checkpoint)
        h.db = IdentityDB(f["user"], None)
        b = r.task_bootstrap
        r.task_bootstrap = replace(b, task_id=UUID(f['task']), conversation_id=UUID(f['conv']),
            actor_user_id=UUID(f['user']), input_message_id=UUID(f['message']),
            original_goal=request_parts[0].text,
            execution_identity=b.execution_identity.model_copy(update={'workspace_owner_id': f['user']}))
        r.task_id, r.turn_id, r.conversation_id = f['task'], f['turn'], f['conv']
        p.execution_context = replace(p.execution_context, task_id=f['task'], conversation_id=f['conv'],
            actor_user_id=f['user'], workspace_owner_id=f['user'])
        q = replace(q, task_id=f['task'], conversation_id=f['conv'], user_id=f['user'], content=request_parts,
                    context_anchor=SimpleNamespace(input_message_id=f['message'],
                        base_revision=1 if edit_selected else 0 if first_upload else None))
        from services.agent.image.ecommerce_planner.workflow import WorkflowBinding, ImageRequestContext
        action = intent or ('write' if followup else 'generate' if first_upload else 'edit' if edit_selected or with_original else 'generate')
        requested_size = ({'aspect_ratio':'3:4'} if scenario.startswith('inline-image-to-image') or image_repair or request_followup
            else {'mode':'auto'} if edit_selected and not previous_edit else
            {'aspect_ratio':'3:4','resolution':'2K'} if new_output else {})
        if sixth:
            requested_size = {'mode':'inherit_reference'}
        frame = ImageRequestContext(size=requested_size, canvas_image=(2 if second_base else 1) if multi_edit else None,
            reference_usage='input' if automatic_output else None)
        value = WorkflowBinding(kind='ordinary_image', root_task_id=str(r.task_bootstrap.task_id),
            window_task_id=f['task'], generation_run_id=f['task'], intent=action, request_context=frame)
        frozen = value.model_dump(mode='json')
        q.params['_ecom_workflow'] = frozen
        r.workflow_projection = frozen
        with psycopg.connect(content_db) as c:
            c.execute("UPDATE tasks SET request_params=jsonb_set(request_params,'{_ecom_workflow}',%s) WHERE id=%s",
                      (Jsonb(frozen), f['task']))
        p.messages = [{'role':'user','content':request_parts[0].text}]
        p.core_tools.append(build_tool_catalog().require('generate_image').to_schema())
        return r, p, h, q

    r, p, h, q = runtime_case(parts)
    if request_followup:
        from services.task_execution import request_resolution
        with connect(f) as connection:
            snapshot = connection.execute('SELECT read_agent_request_context(%s,%s)', (f['task'], f['token'])).fetchone()[0]
        r.checkpoint_base[request_resolution.CONTEXT] = snapshot
        request_resolution.freeze(r, q, {'kind': 'request', 'basis': 'active_request', 'source_message_id': original_message})
    if previous_edit:
        from tests.test_model_directed_records import operation_state
        _, previous_state = operation_state('accepted')
        previous_state = previous_state.model_copy(update={'operations': (
            previous_state.operations[0].model_copy(update={'receipt_ref': 'task:' + image_task}),)})
        r.task_followup_candidate = {'state': previous_state.model_dump(mode='json')}
    def tool_chunk(name, *, arguments):
        return StreamChunk(tool_calls=[ToolCallDelta(index=0,id=name,name=name,arguments_delta=arguments)])

    if followup:
        if write_once or automatic_output:
            from services.prompt_builder.layers.user_layer import UserLayer, UserMessageInput
            from services.handlers.chat_context.image_sources import image_sources

            discovered, = image_sources({'id': original_message, 'role': 'user',
                                         'content': [part.model_dump(mode='json') for part in parts]},
                                        visible_indices=[1])
            discovered['canvas'] = {'width': 1024, 'height': 1024, 'aspect_ratio': '1:1'}
            p.messages = [UserLayer.render(UserMessageInput(
                question, image_sources=[discovered], image_urls=[parts[1].url])).user_message]
        elif not automatic_output:
            for item in first_document['items']:
                if fifth or sixth:
                    item['materials'] = materials
                else:
                    for material in item['materials']:
                        material['reference']['message_id'] = original_message
            first_arguments = json.dumps({'document':first_document},ensure_ascii=False)
        registration_rounds = 0

        async def register(**kwargs):
            nonlocal registration_rounds
            registration_rounds += 1
            assert registration_rounds == 1, json.loads([m for m in p.messages if m.get('role') == 'tool'][-1]['content'])
            if write_once:
                assert '服务器目标尺寸预检' not in str(kwargs['messages'])
                assert 'inherit_reference' not in str(kwargs['messages'])
                parameters = next(tool['function']['parameters'] for tool in kwargs['tools']
                                  if tool['function']['name'] == co.SAVE)
                assert parameters['$defs']['ContentItem']['required'] == ['title', 'body']
            if automatic_output:
                assert co.OUTPUT_START not in str(kwargs['messages'][-1]['content'])
                assert any(part.get('type') == 'image_url' for message in kwargs['messages']
                           if message['role'] == 'user' and isinstance(message['content'], list)
                           for part in message['content'])
                for index in range(0, len(first_output), 101):
                    yield StreamChunk(content=first_output[index:index + 101])
                yield StreamChunk(finish_reason='stop')
            else:
                yield tool_chunk(co.SAVE, arguments=first_arguments)

        if not history_import:
            from tests.legacy_content_fixtures import stage_legacy_response
            if automatic_output:
                await stage_legacy_response(r,p,q,first_output)
            else:
                await stage_legacy_response(r,p,q,calls=[{'id': 'original-save', 'name': co.SAVE,
                    'arguments': first_arguments}], source='tool')
            registration_rounds = 1  # The original author round predates the upgrade.
        registered_sink, registered_blocks, _ = await run_content_loop(r, p, h, q, register)
        saved_block, = [block for block in registered_blocks if block['type'] == 'text']
        if history_import:
            from services.handlers.chat.outcome_builder import build_content_parts

            assert saved_block['text'] == registered_sink.text == first_output
            assert not co.catalog(r.task_execution_state) and registration_rounds == 1
            h._execute_tool_calls.assert_not_awaited()
            reply = [part.model_dump(mode='json', exclude_none=True)
                     for part in build_content_parts(registered_blocks, fallback_text='')]
            _old, f, history_message, _, _ = new_turn(content_db, old=f, text=later_question, reply=reply)
            r, p, h, q = runtime_case([TextPart(text=later_question)], intent='repeat' if regeneration else 'execute_saved')
            row = selection = None
        else:
            assert saved_block['text'].count(body) == 1
            assert registered_sink.text == (first_output if quoted else '')
            assert saved_block['content_delivery_final'] and registration_rounds == 1
            if automatic_output:
                assert p.messages[-1] == {'role': 'assistant', 'content': saved_block['text']}
            else:
                assert json.loads(p.messages[-1]['content'])['ok'] is True
            h._execute_tool_calls.assert_not_awaited()
            row, = co.catalog(r.task_execution_state)
            selection = {'artifact_id': row['artifact_id'], 'item_index': item_index}
            if write_once or automatic_output:
                from services.handlers.chat.outcome_builder import build_content_parts

                artifact, saved_doc, saved_item = co.load(r.task_execution_state, selection)
                saved = co.ContentRecord.model_validate_json(artifact.inline_text)
                assert saved_block['content_artifact_id'] == artifact.id
                assert saved_block['text'] == co.render(saved_doc, saved.display_gaps)
                assert saved_item.body == body
                if saved_item.materials:
                    assert all(m.reference.message_id == original_message and m.usage == 'input' for m in saved_item.materials)
                delivered, = [part for part in build_content_parts(registered_blocks, fallback_text='') if part.type == 'text']
                assert delivered.content_artifact_id == artifact.id and delivered.text == saved_block['text']
                source, = saved.source_images
                assert source.name == source_name
                assert source.reference.model_dump(exclude_none=True) == {'message_id': original_message, 'content_index': 1}
                if automatic_output:
                    assert [i.body for i in saved_doc.items] == [i['body'] for i in output_items]
                    assert all(saved_block['text'].count(i['body']) == 1 for i in output_items)
                    assert co.OUTPUT_START not in saved_block['text']
                if not saved_item.materials:
                    selection['source_image_indices'] = [1]
            old_task_id = f['task']
            _old, f, previous, _obs, _merged = new_turn(content_db, old=f, text=later_question)

            async def transfer(source, observation, payload):
                with connect(f) as connection:
                    return adopt(connection, f, source, observation, payload)

            r, p, h, q = runtime_case([TextPart(text=later_question)], intent='repeat' if regeneration else 'execute_saved')
            r.task_followup_candidate = previous
            r.task_followup_adopt = transfer

            selection_rounds = 0

            async def select(**kwargs):
                from services.handlers.chat.content_tools import IMAGE_CALL_REPAIR

                nonlocal selection_rounds
                selection_rounds += 1
                if tool_omission and selection_rounds == 1:
                    yield StreamChunk(content='图片已提交。', finish_reason='stop')
                    return
                if tool_omission:
                    assert any(m.get('content') == IMAGE_CALL_REPAIR for m in kwargs['messages'])
                tool = next(tool['function'] for tool in kwargs['tools'] if tool['function']['name'] == 'generate_image')
                selector = tool['parameters']['properties']['content_source']
                assert selector['required'] == ['artifact_id'] and 'sha256' not in selector['properties']
                assert {'item_index', 'plan_id'} <= selector['properties'].keys()
                assert 'activate_skill' not in {tool['function']['name'] for tool in kwargs['tools']}
                if write_once or automatic_output:
                    context = next(m for m in kwargs['messages'] if m['role'] == 'system' and
                                   str(m.get('content', '')).startswith('[Model-directed execution]'))
                    facts = json.loads(context['content'].split('\n')[-1])
                    offered, = facts['previous_content_objects']
                    if saved_item.materials:
                        assert offered['items'][item_index-1]['has_bound_inputs']
                    else:
                        assert offered['source_images'] == [{'index': 1, 'name': source.name}]
                        assert 'source_image_indices' in selector['properties']
                selected = {**selection, 'regenerate': later_question} if regeneration else selection
                if regeneration and selection_rounds == 2:
                    with pytest.raises(co.TaskError):
                        co.load(r.task_execution_state, {**selection, 'sha256': '0' * 64})
                    selected = {**selected, 'artifact_id': 'old-plan'}
                if regeneration and selection_rounds == 3:
                    error = next(m['content'] for m in reversed(kwargs['messages']) if m['role'] == 'tool')
                    result = json.loads(error.splitlines()[0])
                    assert result['recovery'] == {'action': 'reload_source'}
                    assert result['submission_state'] == 'not_dispatched'
                yield tool_chunk('generate_image', arguments=json.dumps({'content_source': selected}))

            with pytest.raises(FollowupRestart):
                await run_content_loop(r, p, h, q, select)
            assert selection_rounds == (3 if regeneration else 2 if tool_omission else 1)
            if tool_omission:
                from services.handlers.chat import content_tools
                assert content_tools.checkpoint_state(r)['image_call_repair_input'] == f['message']
            h._execute_tool_calls.assert_not_awaited()
            with connect(f) as connection:
                checkpoint_state = connection.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                    (f['task'],)).fetchone()[0]
            r, p, h, q = runtime_case([TextPart(text=later_question)], intent='repeat' if regeneration else 'execute_saved')
            r.checkpoint_base = checkpoint_state
            r.task_execution_state = TaskState.model_validate(checkpoint_state['_task_execution'])
            assert str(r.task_execution_state.root_task_id) == old_task_id
            r.committed_task_execution_revision = r.task_execution_state.revision
            r.task_user_changes = restore_changes(checkpoint_state, root_task_id=old_task_id, owner_task_id=f['task'])
            r._steer_messages.extend(item.message for item in r.task_user_changes.items if not item.delivered)
            restore_plan(r, checkpoint_state)
            p.messages = copy.deepcopy(checkpoint_state['messages'])

    database = LocalDBClient(psycopg.conninfo.make_conninfo(content_db, user='everydayai'), min_size=1, max_size=4)
    scoped = ScopedDatabaseClient(database, DatabaseScope(f['user'], None, DatabaseAccessKind.RUNTIME))
    h.db = scoped
    h._actor_runtime = r
    r.task_image_resource_resolver = create_resolver(h, q, p.execution_context)
    store = typed_store(f)
    r.task_operation_store = store
    receipts = []

    async def dispatch(calls, *args, task_image_operations, **kwargs):
        nonlocal crashed
        assert len(calls) == 1
        raw = calls[0]
        native = json.loads(raw['arguments'])
        assert native['prompt'] == (execution_body if multi_edit else body)
        if 'aspect_ratio' in native:
            assert native['aspect_ratio'] == ratio
        if followup:
            saved_source = native['source_prompt']['content_object']['source']
            assert saved_source == {**selection, 'sha256': row['sha256']}
            assert raw['id'].endswith(':continued') != history_import
        parsed = ToolCall(raw['id'], raw['name'], native)
        binding = task_image_operations.bindings[raw['id']]
        if kwargs.get('recovery_only'):
            assert after_acceptance and crashed
            context = replace(p.execution_context, call_id=parsed.call_id)
            actor = SimpleNamespace(_actor_enabled=True, _actor_invocation_store=object(),
                                    _actor_turn_id=f['turn'], _actor_execution_token=f['token'])
            lifecycle = task_image_operations.lifecycle(actor, context, parsed.call_id, recovery_only=True)
            replay = await lifecycle.replay(parsed, context, ToolPolicy(store.registry).decide(parsed.name, context, native))
            assert replay.metadata.get('reconciled') and replay.execution.replayed
            receipts.append(replay.metadata)
            return [(raw, replay, False, '原任务已受理')]
        result = await store.begin(r.task_execution_state, step_id=binding.step_id, effect_key=binding.effect_key,
                                   effect_version=binding.effect_version, call=parsed)
        assert result.outcome == 'execute'
        task_image_operations.adopt(result)
        owner = SimpleNamespace(db=scoped, task_id=f['task'], conversation_id=f['conv'], user_id=f['user'],
            workspace_user_id=f['user'], context_scope='user', personal_context_allowed=True, org_id=None,
            execution_mode='interactive', resource_manifest=None, image_execution_token=f['token'],
            cancellation_event=r.cancellation_event, _task_execution_state=r.task_execution_state)
        context = replace(p.execution_context, call_id=parsed.call_id)
        decision = ToolPolicy(store.registry).decide(parsed.name, context, native)
        assert decision.outcome == 'allow'
        token = _dispatch_call_id.set(parsed.call_id)
        try:
            if with_original:
                with pytest.raises(ChatImageNotAcceptedError):
                    await ImageHandler(scoped).accept_chat_image(owner, {**native, 'prompt': '不完整'})
            result_from_tool = await MediaToolMixin._generate_image(owner, native)
            receipt = result_from_tool.metadata
            if after_acceptance and not crashed:
                assert receipt['accepted'] is True
                crashed = True
                raise RestartTest
            repeated = await ImageHandler(scoped).accept_chat_image(owner, native)
        finally:
            _dispatch_call_id.reset(token)
        assert receipt['task_id'] == repeated['task_id']
        receipts.append(receipt)
        wrapped = ToolResult.wrap(result_from_tool, call=parsed, context=context, decision=decision)
        committed = await store.complete_invocation(r.task_execution_state, operation_id=result.operation.id,
            result=wrapped, status='accepted', receipt_ref='task:'+receipt['task_id'])
        task_image_operations.adopt(committed)
        return [(raw, wrapped, False, '已受理')]

    h._execute_tool_calls.side_effect = dispatch
    doc = {'title':'本轮生成输入','items':[{'title':'第一个结果','body':body,'materials':materials,
           'options':{'aspect_ratio':ratio, 'resolution':'1K', 'output_format':'png'}}]}
    if first_upload or edit_selected:
        doc['items'][0]['options'] = {
            'size_requirement': {'mode': 'inherit_reference'}, 'resolution': '1K' if first_upload else '4K',
        }
    execution_body = ('保留产品结构。画布尺寸按平台输出规格适配。输出比例以平台输出规格为准。'
                      if sixth else ('输入图片1对应用户图1。\n输入图片2对应用户图2。\n编辑底图为输入图片' + ('2（用户图2）' if second_base else '1（用户图1）') + '。\n\n' + body) if multi_edit else body)
    model_arguments = {'draft': doc['items'][0]}
    if inline and q.params['_ecom_workflow']['intent'] == 'edit' and not previous_edit:
        model_arguments = {
            'source_message_id': materials[1 if second_base else 0]['reference']['message_id'],
            'source_content_index': materials[1 if second_base else 0]['reference']['content_index'],
            'edit_instruction': body,
            **({'materials': materials[:1] if second_base else materials[1:]} if multi_edit else {}),
        }
    if previous_edit:
        model_arguments = {'previous_result_edit': body}
        if 'mixed' in scenario or scenario.endswith('-explicit'):
            model_arguments['edit_instruction'] = body
        if scenario.endswith('-explicit'):
            model_arguments.update(source_message_id=materials[0]['reference']['message_id'], source_content_index=0)
    seen = 0
    if not followup:
        row = selection = None

    async def model(**kwargs):
        nonlocal seen, row, selection
        seen += 1
        if request_followup and seen == 1:
            visible = {tool['function']['name'] for tool in kwargs['tools']}
            assert {'resolve_request_target', 'respond_without_execution'} <= visible
            facts = next(json.loads(message['content'].split('\n')[-1]) for message in reversed(kwargs['messages'])
                         if message.get('role') == 'system' and message.get('content', '').startswith('[Model-directed execution]'))
            assert facts['current_request']['resolution']['target']['source_message_id'] == original_message
        if history_import:
            if seen == 1:
                yield tool_chunk('read_conversation_text', arguments=json.dumps({'message_id': history_message}))
            elif seen == 2:
                result = json.loads(next(m['content'] for m in reversed(kwargs['messages']) if m['role'] == 'tool'))
                original_reply, = result['messages']
                assert original_reply['text'] == first_output
                arguments = {'continue_execution': True, 'message_source': {
                    'message_id': history_message, 'content_index': original_reply['content_index'],
                    'title': '封面提示词', 'items': [
                        {'title': '第三条', 'first_line': first_line, 'last_line': last_line},
                    ],
                }}
                from services.handlers.chat.content_tools import prepare_message_content

                source = co.MessageContentSource.model_validate(arguments['message_source'])
                with pytest.raises(ValueError, match='CONTENT_MESSAGE_SOURCE_UNAVAILABLE_OR_CHANGED'):
                    await asyncio.to_thread(prepare_message_content, scoped, q.task_id, p.execution_context,
                        source, {f"{history_message}:{original_reply['content_index']}": {
                            'sha256': '0' * 64, 'context_revision': original_reply['context_revision'],
                        }})
                yield tool_chunk(co.SAVE, arguments=json.dumps(arguments))
            elif seen == 3:
                assert co.catalog(r.task_execution_state), json.loads([m for m in p.messages if m.get('role') == 'tool'][-1]['content'])
                row, = co.catalog(r.task_execution_state)
                selection = {'artifact_id': row['artifact_id'], 'item_index': 1}
                artifact, selected_document, item = co.load(r.task_execution_state, ref(row))
                assert item.body == body
                record = co.ContentRecord.model_validate_json(artifact.inline_text)
                proof = json.loads(selected_document.notes)['message_source']
                assert proof['message_id'] == history_message
                assert proof['sha256'] == hashlib.sha256(first_output.encode()).hexdigest()
                assert record.source_images[0].reference.message_id == original_message
                assert [material.reference for material in item.materials if material.usage == 'input'] == [
                    record.source_images[0].reference]
                yield tool_chunk('generate_image', arguments=json.dumps({'content_source': selection}))
            else:
                assert receipts and seen == 4
                yield StreamChunk(content='图片任务已受理。')
        elif followup:
            assert receipts and seen == 1, 'A checked selection should resume before asking the model again'
            yield StreamChunk(content='图片任务已受理。')
        elif inline:
            if repairs_arguments and seen == 1:
                if bad_edit_source:
                    wrong_source = {**model_arguments, 'source_message_id': str(uuid4())}
                    yield tool_chunk('generate_image', arguments=json.dumps(wrong_source, ensure_ascii=False))
                elif edit_selected:
                    yield tool_chunk('generate_image', arguments=json.dumps({'content_source': {
                        'artifact_id': 'old-plan', 'item_index': 1, 'regenerate': question,
                        'image_override': [materials[0]['reference']],
                    }}))
                else:
                    yield tool_chunk('generate_image', arguments='{"draft": <invalid>}')
                return
            if seen == (2 if repairs_arguments else 1):
                if repairs_arguments:
                    rejection = next(m['content'] for m in reversed(kwargs['messages']) if m['role'] == 'tool')
                    action = 'reload_source' if bad_edit_source else 'repair_arguments'
                    assert json.loads(rejection.splitlines()[0])['recovery']['action'] == action
                    assert not receipts and not co.objects(r.task_execution_state)
                offered = next(tool['function']['parameters'] for tool in kwargs['tools']
                               if tool['function']['name'] == 'generate_image')
                if 'edit_instruction' in model_arguments or previous_edit:
                    assert set(offered['properties']) == {'source_message_id', 'source_content_index', 'source_reference', 'edit_instruction', 'materials'}
                    assert offered['required'] == ['edit_instruction']
                    assert any(set(branch['required']) == {'source_message_id', 'source_content_index'} for branch in offered['oneOf'])
                    assert 'previous_result_edit' not in offered['properties']
                else:
                    assert 'draft' in offered['properties']
                    assert offered['$defs']
                if previous_edit:
                    # Simulate the old transport contract only for legacy edit/restart cases.
                    # The current public definition must reject this exact legacy payload.
                    from services.task_execution.inline_image_action import PreviousResultEdit
                    from services.tools.model_contracts import offered_argument_error
                    from tests.tool_runtime_support import sampled_attempt
                    assert offered_argument_error('generate_image', model_arguments, offered, public=True)
                    legacy_tools = copy.deepcopy(kwargs['tools'])
                    image = next(t['function'] for t in legacy_tools if t['function']['name'] == 'generate_image')
                    image['parameters'] = PreviousResultEdit.model_json_schema()
                    attempt = sampled_attempt(legacy_tools, kwargs.get('tool_choice'))
                    chunk = tool_chunk('generate_image', arguments=json.dumps(model_arguments, ensure_ascii=False))
                    chunk.attempt_context = attempt
                    yield chunk
                else:
                    yield tool_chunk('generate_image', arguments=json.dumps(model_arguments, ensure_ascii=False))
            else:
                assert receipts and seen == (3 if repairs_arguments else 2), kwargs['messages'][-4:]
                yield StreamChunk(content='图片任务已受理。')
        elif seen == 1:
            args = {'document':copy.deepcopy(doc),'continue_execution':True}
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='save',name=co.SAVE,
                                                        arguments_delta=json.dumps(args, ensure_ascii=False))])
        elif seen == 2:
            row, = co.catalog(r.task_execution_state)
            assert co.load(r.task_execution_state, ref(row))[2].body == body
            assert any(t['function']['name'] == 'generate_image' for t in kwargs['tools'])
            yield StreamChunk(tool_calls=[ToolCallDelta(index=0,id='run',name='generate_image',
                                                        arguments_delta=json.dumps({'content_source': {'artifact_id': row['artifact_id'], 'item_index': 1}}))])
        else:
            assert receipts and seen == 3, p.messages[-4:]
            yield StreamChunk(content='图片任务已受理。')

    try:
        if interrupted:
            with pytest.raises(RestartTest):
                await run_content_loop(r, p, h, q, model)
            assert crashed and seen == 1 and not receipts
            with psycopg.connect(content_db) as connection:
                restored = connection.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                    (f['task'],)).fetchone()[0]
            r, p, h, q = runtime_case(parts)
            r.checkpoint_base = copy.deepcopy(restored)
            r.task_execution_state = TaskState.model_validate(restored['_task_execution'])
            r.committed_task_execution_revision = r.task_execution_state.revision
            p.messages = copy.deepcopy(restored['messages'])
            h.db = scoped
            h._actor_runtime = r
            r.task_image_resource_resolver = create_resolver(h, q, p.execution_context)
            r.task_operation_store = store
            h._execute_tool_calls.side_effect = dispatch
            monkeypatch.setattr(settings, 'chat_single_image_edit_enabled' if flat_edit
                                else 'chat_inline_image_enabled', False)
        else:
            restored = {}
        if not inline and not followup:
            from tests.legacy_content_fixtures import stage_legacy_response
            await stage_legacy_response(r,p,q,calls=[{'id': 'save', 'name': co.SAVE,
                'arguments': json.dumps({'document':copy.deepcopy(doc),'continue_execution':True},ensure_ascii=False)}], source='tool')
            seen = 1  # Original persisted author call; subsequent rounds remain real.
        sink, blocks, _ = await run_content_loop(r, p, h, q, model, blocks=copy.deepcopy(restored.get('content_blocks', [])))
        expected_rounds = 1 if request_followup else 4 if history_import else 1 if followup else 2 if inline and not repairs_arguments else 3
        assert seen == expected_rounds and len(receipts) == 1, blocks
        if inline:
            from services.task_execution.inline_image_action import read_record
            from services.task_execution.pending_batch import pending_calls
            record = read_record(r)
            saved, = co.objects(r.task_execution_state)
            assert saved.id == record.reference.artifact_id and saved.source_call_id == record.save_id
            assert not pending_calls(p.messages)[0]
            external_calls = [c for msg in p.messages for c in msg.get('tool_calls') or []]
            assert [item['function']['name'] for item in external_calls] == ['generate_image'] * (2 if repairs_arguments else 1)
            assert json.loads(external_calls[-1]['function']['arguments']) == model_arguments
        assert body not in sink.text and not any(body in block.get('text','') for block in blocks)
        receipt = receipts[0]
        assert receipt['accepted'] is True and receipt['completed'] is False
        assert all(event.args[2]['type'] == 'message_pending' for event in ws.await_args_list)
        child = {'id':receipt['task_id'],'user_id':f['user'],'org_id':None}
        worker = ChatImageLifecycle(database, settings)
        queued = await worker.refresh(child)
        snapshot = queued['request_params'][REQUEST_KEY]
        assert snapshot['mode'] == ('image_to_image' if with_original else 'text_to_image')
        assert snapshot['prompt_sha256'] == hashlib.sha256(execution_body.encode()).hexdigest()
        assert [(x['workspace_path'],x['content_sha256']) for x in snapshot['references']] == (
            [(file_path, input_sha), *([(style_path, input_sha)] if multi_edit else [])] if with_original else [])
        expected_ratio = 'auto' if inline and not with_original else ratio
        assert (snapshot['aspect_ratio'],snapshot['resolution'],snapshot['output_format']) == (expected_ratio,resolution,'png')
        assert snapshot['origin']['input_message_id'] == f['message']
        if regeneration:
            assert snapshot['variant_id'] == f"regenerate:{f['message']}"
        if with_original:
            reference = snapshot['references'][0]
            if edit_selected:
                assert reference['message_id'] == materials[0]['reference']['message_id']
            edge = 1024 if fifth or write_once or automatic_output else 1254
            assert (reference['width'], reference['height']) == ((739, 981) if first_upload or sixth or edit_selected else (edge, edge))

        requests = []
        external_id = 'local-' + str(uuid4())

        def provider_http(request):
            assert request.url.path == '/api/v1/jobs/createTask'
            serialized = json.loads(request.content)['input']
            assert serialized['prompt'] == execution_body
            assert serialized.get('aspect_ratio', serialized.get('image_size')) == expected_ratio
            assert serialized['resolution'] == resolution
            urls = ['https://local.invalid/' + file_path, *(['https://local.invalid/' + style_path] if multi_edit else [])]
            assert (urls in serialized.values()) == with_original
            requests.append(serialized)
            return httpx.Response(200, json={'code':200, 'msg':'success', 'data':{'taskId':external_id}})

        client = KieClient('isolated-unused')
        client._client = httpx.AsyncClient(base_url='https://local.invalid',
            transport=httpx.MockTransport(provider_http), trust_env=False)
        monkeypatch.setattr(client, '_schedule_shadow_upload', Mock())
        monkeypatch.setattr('services.adapters.factory.create_image_adapter',
            lambda model, **kwargs:KieImageAdapter(client, model))
        # Once the placeholder exists, submit through the real worker and then
        # inject a local fixture as the supplier's completed result.
        await worker.submit(queued)
        saved = await worker.refresh(child)
        assert saved['external_task_id'] == external_id
        out_path = 'generated/local-replay.png'
        image_path = FileExecutor(str(tmp_path), f['user'], None).resolve_safe_path(out_path)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB',(30,40) if ratio == '3:4' else (30,30)).save(image_path)
        owner_hash = hashlib.md5(f['user'].encode(), usedforsecurity=False).hexdigest()[:8]
        output_url = f'https://local.invalid/workspace/personal/{owner_hash}/{out_path}'
        monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts',
            lambda:frozenset({'local.invalid'}))
        monkeypatch.setattr('services.file_upload.persist_media_urls_to_workspace',
            AsyncMock(return_value=[{'url':output_url,'workspace_path':out_path}]))
        await worker.rpc(child,'record_chat_image_provider_result',
            p_result={'status':'success','image_urls':['https://local.invalid/provider-result']})
        await worker.finish_recorded(await worker.refresh(child))
        await worker.advance(await worker.refresh(child))
        assert len(requests) == 1
        final = ws.await_args_list[-1].args[2]
        assert final['type'] == 'message_done' and final['task_id'] == receipt['task_id']
        assert final['message_id'] == receipt['message_id']
        displayed, = final['payload']['message']['content']
        assert displayed['url'] == output_url and UUID(displayed['asset_id'])
        assert displayed['quality_checks']['size_matches'] is True
        if replay_dir := os.getenv('CHAT_EXECUTION_WS_REPLAY_DIR'):
            pending = ws.await_args_list[0].args[2]
            Path(replay_dir, scenario + '.json').write_text(json.dumps([pending, final], default=str))
        with psycopg.connect(content_db) as connection:
            status, content = connection.execute('SELECT status,content FROM messages WHERE id=%s',
                (receipt['message_id'],)).fetchone()
            assert status == 'completed' and json.loads(content)[0]['url'] == output_url
            assert connection.execute('SELECT count(*) FROM user_assets WHERE id=%s',
                (displayed['asset_id'],)).fetchone()[0] == 1
            prompt, metadata = connection.execute('SELECT prompt,metadata FROM user_asset_refs WHERE source_task_id=%s',
                (receipt['task_id'],)).fetchone()
            assert prompt == execution_body and metadata['request_hash'] == snapshot['request_hash']
            assert connection.execute('SELECT amount,status FROM credit_transactions WHERE task_id=%s',
                (receipt['task_id'],)).fetchall() == [(snapshot['estimated_credits'], 'confirmed')]
            remaining_credits, = connection.execute('SELECT credits FROM users WHERE id=%s',
                                                   (f['user'],)).fetchone()
            assert initial_credits - remaining_credits == snapshot['estimated_credits']
            if inline:
                assert connection.execute(
                    "SELECT count(*) FROM tasks WHERE type='image' AND user_id=%s",
                    (f['user'],),
                ).fetchone()[0] == 1
    finally:
        database.pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('sample', ['ordinary', 'skill'])
async def test_real_remaining_plans_keep_original_and_new_upload_can_replace_it(content_db, monkeypatch, tmp_path, sample):
    """Real text and original bytes, local model decisions and worker transport."""
    import hashlib
    import io
    import json
    import os
    import re
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    import httpx
    from PIL import Image
    from psycopg.types.json import Jsonb
    from core.config import get_settings
    from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
    from core.local_db import LocalDBClient
    from schemas.message import ImagePart, TextPart
    from services.adapters.kie.client import KieClient
    from services.adapters.kie.image_adapter import KieImageAdapter
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.file_executor import FileExecutor
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.handlers.chat_image_lifecycle import ChatImageLifecycle
    from services.handlers.chat_image_request import REQUEST_KEY
    from services.media_tool_executor import MediaToolMixin
    from services.task_execution.artifact_reader import TaskArtifactReader
    from services.task_execution.direct_loop import restore_plan
    from services.task_execution.followup import FollowupRestart
    from services.task_execution.image_resources import create_resolver
    from services.task_execution.user_changes import restore
    from services.tools import ToolCall, ToolResult
    from services.tools.catalog import build_tool_catalog
    from services.tools.dispatcher import _dispatch_call_id
    from services.tools.policy import ToolPolicy
    from tests.test_content_objects import run_content_loop
    from tests.test_task_execution_operations_postgres import typed_store

    evidence = os.getenv('CHAT_IMAGE_CONTINUITY_REPLAY')
    if not evidence:
        pytest.skip('Private conversation and original image required')
    capture = json.loads((Path(evidence) / 'replay.json').read_text())
    initial, visible, turns = capture['initial'], capture['draft']['content'][0]['text'], capture['turns']
    original = initial['content'][1]
    raw = (Path(os.environ['CHAT_THIRD_PLAN_RECORD']) / 'original.png').read_bytes()
    archived = json.loads((Path(os.environ['CHAT_THIRD_PLAN_RECORD']) / 'record.json').read_text())
    archived_image = json.loads(archived['messages'][0]['content'])[1]
    assert archived_image['original_url'] == original['original_url']
    assert archived_image['workspace_path'] == original['workspace_path'] and len(raw) == original['size']
    # The offline model uses the recorded visible Markdown, including exact newlines.
    mixed = None
    if sample == 'skill':
        import base64
        path = os.getenv('CHAT_CONTENT_DUPLICATE_RECORD')
        if not path:
            pytest.skip('Private original Skill conversation required')
        record = json.loads(Path(path).read_text())
        initial = record['messages'][1]
        original = initial['content'][1]
        visible = record['mixed']['content']
        mixed = record['mixed']['tool_calls']
        raw = base64.b64decode(record['original']['raw_b64'])
        assert original['workspace_path'] == record['original']['path']
    expected_fourth = {
        'ordinary': '7635318a2ad3f8d42ea117579481c8037be7dd510a746c6cbd6b62ac8ae1f1a7',
        'skill': '68fc87a916ddf18372a81b615773bccb0ca1736f1aee51dfe435b5a70a67d907',
    }[sample]

    f = seed(content_db)
    settings = get_settings().model_copy(update={'file_workspace_root': str(tmp_path),
        'chat_image_async_enabled': True, 'agent_task_execution_enabled': True})
    monkeypatch.setattr('core.config.get_settings', lambda: settings)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())
    ws = AsyncMock()
    monkeypatch.setattr('services.websocket_manager.ws_manager.send_to_task_or_user', ws)
    monkeypatch.setattr('api.deps.get_task_limit_service', AsyncMock(return_value=SimpleNamespace(
        acquire_image_slot=AsyncMock(), release=AsyncMock())))
    monkeypatch.setattr(FileExecutor, 'get_cdn_url', lambda _, path: 'https://local.invalid/' + path)
    files = FileExecutor(str(tmp_path), f['user'], None)
    replacement = io.BytesIO()
    Image.new('RGB', (300, 400), 'navy').save(replacement, format='PNG')
    replacement_bytes = replacement.getvalue()
    old_path, new_path = original['workspace_path'], 'new-task/product.png'
    image_bytes = {old_path: raw, new_path: replacement_bytes}
    for path, data in image_bytes.items():
        local = files.resolve_safe_path(path)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)

    database = LocalDBClient(psycopg.conninfo.make_conninfo(content_db, user='everydayai'), min_size=1, max_size=4)
    scoped = ScopedDatabaseClient(database, DatabaseScope(f['user'], None, DatabaseAccessKind.RUNTIME))
    provider_requests, submitted = [], []

    def create_task(request):
        assert request.url.path == '/api/v1/jobs/createTask'
        data = json.loads(request.content)['input']
        provider_requests.append(data)
        return httpx.Response(200, json={'code': 200, 'msg': 'success', 'data': {'taskId': str(uuid4())}})

    client = KieClient('isolated-replay')
    client._client = httpx.AsyncClient(base_url='https://local.invalid', transport=httpx.MockTransport(create_task), trust_env=False)
    monkeypatch.setattr(client, '_schedule_shadow_upload', Mock())
    monkeypatch.setattr('services.adapters.factory.create_image_adapter', lambda model, **_: KieImageAdapter(client, model))
    monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts', lambda: frozenset({'local.invalid'}))
    worker = ChatImageLifecycle(database, settings)

    def upload(turn, text, *, image=None):
        parts = [TextPart(text=text)] + ([image] if image else [])
        with psycopg.connect(content_db) as connection:
            connection.execute("""UPDATE messages SET status='completed', context_revision=COALESCE(context_revision,0),
                turn_id=%s,content=%s WHERE id=%s""", (turn['turn'], json.dumps(
                    [part.model_dump(mode='json', exclude_none=True) for part in parts]), turn['message']))
        return parts

    def context(turn, parts):
        async def checkpoint(point, payload):
            with connect(turn) as connection:
                if '_task_execution' in payload:
                    return save(connection, turn, payload, expected=payload['_task_execution_expected_revision'])
                return connection.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                    (turn['task'], turn['token'], point.value, Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]
        runtime, prepared, handler, request = case(checkpoint)
        bootstrap = runtime.task_bootstrap
        runtime.task_bootstrap = replace(bootstrap, task_id=UUID(turn['task']), conversation_id=UUID(turn['conv']),
            actor_user_id=UUID(turn['user']), input_message_id=UUID(turn['message']),
            execution_identity=bootstrap.execution_identity.model_copy(update={'workspace_owner_id': turn['user']}))
        runtime.task_id, runtime.turn_id, runtime.conversation_id = turn['task'], turn['turn'], turn['conv']
        prepared.execution_context = replace(prepared.execution_context, task_id=turn['task'], conversation_id=turn['conv'],
            actor_user_id=turn['user'], workspace_owner_id=turn['user'])
        prepared.messages = [{'role': 'user', 'content': parts[0].text}]
        prepared.content_controls_available = True
        prepared.core_tools.append(build_tool_catalog().require('generate_image').to_schema())
        handler.db, handler._actor_runtime = scoped, runtime
        request = replace(request, task_id=turn['task'], conversation_id=turn['conv'], user_id=turn['user'], content=parts,
                          context_anchor=SimpleNamespace(input_message_id=turn['message'], base_revision=0))
        runtime.task_image_resource_resolver = create_resolver(handler, request, prepared.execution_context)
        runtime.task_operation_store = store = typed_store(turn)
        runtime.task_artifact_reader = TaskArtifactReader(store.db, task_id=turn['task'], execution_token=turn['token'])

        async def dispatch(calls, *args, task_image_operations, **kwargs):
            outcomes = []
            for raw_call in calls:
                args = json.loads(raw_call['arguments'])
                parsed = ToolCall(raw_call['id'], raw_call['name'], args)
                binding = task_image_operations.bindings[raw_call['id']]
                result = await store.begin(runtime.task_execution_state, step_id=binding.step_id, effect_key=binding.effect_key,
                    effect_version=binding.effect_version, call=parsed)
                task_image_operations.adopt(result)
                decision_context = replace(prepared.execution_context, call_id=parsed.call_id)
                decision = ToolPolicy(store.registry).decide(parsed.name, decision_context, parsed.arguments)
                if result.outcome == 'replay':
                    lifecycle = task_image_operations.lifecycle(handler, decision_context, parsed.call_id)
                    replayed = lifecycle.replay_result(result, parsed, decision_context, decision)
                    outcomes.append((raw_call, replayed, False, '已复用'))
                    continue
                assert result.outcome == 'execute'
                owner = SimpleNamespace(db=scoped, task_id=turn['task'], conversation_id=turn['conv'], user_id=turn['user'],
                    workspace_user_id=turn['user'], context_scope='user', personal_context_allowed=True, org_id=None,
                    execution_mode='interactive', resource_manifest=None, image_execution_token=turn['token'],
                    image_composition=kwargs.get('image_composition'), image_skill_snapshot=kwargs.get('image_skill_snapshot', ()),
                    cancellation_event=runtime.cancellation_event, _task_execution_state=runtime.task_execution_state)
                token = _dispatch_call_id.set(parsed.call_id)
                try:
                    output = await MediaToolMixin._generate_image(owner, args)
                finally:
                    _dispatch_call_id.reset(token)
                receipt = output.metadata
                assert receipt['accepted'] is True and receipt['completed'] is False, (receipt, str(output)[:1200])
                wrapped = ToolResult.wrap(output, call=parsed, context=decision_context, decision=decision)
                committed = await store.complete_invocation(runtime.task_execution_state, operation_id=result.operation.id,
                    result=wrapped, status='accepted', receipt_ref='task:' + receipt['task_id'])
                task_image_operations.adopt(committed)
                submitted.append(receipt)
                outcomes.append((raw_call, wrapped, False, '已受理'))
            return outcomes

        handler._execute_tool_calls.side_effect = dispatch
        return runtime, prepared, handler, request

    async def publish(turn, receipts, expected_bodies, expected_path, expected_ratio):
        for receipt, body in zip(receipts, expected_bodies, strict=True):
            child = {'id': receipt['task_id'], 'user_id': turn['user'], 'org_id': None}
            queued = await worker.refresh(child)
            snapshot = queued['request_params'][REQUEST_KEY]
            assert snapshot['mode'] == 'image_to_image' and snapshot['prompt'] == body
            assert (snapshot['aspect_ratio'], snapshot['resolution'], snapshot['output_format']) == (expected_ratio, '1K', 'png')
            reference, = snapshot['references']
            assert reference['workspace_path'] == expected_path
            assert reference['content_sha256'] == hashlib.sha256(image_bytes[expected_path]).hexdigest()
            await worker.submit(queued)
            external = provider_requests[-1]
            assert external['prompt'] == body and ['https://local.invalid/' + expected_path] in external.values()
            assert external.get('aspect_ratio', external.get('image_size')) == expected_ratio
            assert external['resolution'] == '1K'
            path = 'generated/' + receipt['task_id'] + '.png'
            local = files.resolve_safe_path(path)
            local.parent.mkdir(parents=True, exist_ok=True)
            Image.new('RGB', (30, 40) if expected_ratio == '3:4' else (30, 30)).save(local)
            user_hash = hashlib.md5(turn['user'].encode(), usedforsecurity=False).hexdigest()[:8]
            url = f'https://local.invalid/workspace/personal/{user_hash}/{path}'
            monkeypatch.setattr('services.file_upload.persist_media_urls_to_workspace',
                AsyncMock(return_value=[{'url': url, 'workspace_path': path}]))
            await worker.rpc(child, 'record_chat_image_provider_result',
                p_result={'status': 'success', 'image_urls': ['https://local.invalid/replay']})
            await worker.finish_recorded(await worker.refresh(child))
            await worker.advance(await worker.refresh(child))
            events = [event.args[2] for event in ws.await_args_list if event.args[2]['task_id'] == receipt['task_id']]
            assert events[0]['type'] == 'message_pending'
            assert events[-1]['type'] == 'message_done'
            displayed, = events[-1]['payload']['message']['content']
            assert displayed['url'] == url and displayed['quality_checks']['size_matches'] is True
            if directory := os.getenv('CHAT_EXECUTION_WS_REPLAY_DIR'):
                key = f'continuity-{sample}-{len(provider_requests)}'
                Path(directory, key + '.json').write_text(json.dumps([events[0], events[-1]], default=str))
                Path(directory, key + '-request.json').write_text(json.dumps({
                    'provider': 'local MockTransport', 'prompt_sha256': hashlib.sha256(external['prompt'].encode()).hexdigest(),
                    'prompt_characters': len(external['prompt']), 'includes_negative_section': '## 负面提示词' in external['prompt'],
                    'reference_sha256': reference['content_sha256'], 'aspect_ratio': snapshot['aspect_ratio'],
                    'resolution': snapshot['resolution'], 'output_format': snapshot['output_format'],
                    'receipt': receipt['accepted'], 'first_event': events[0]['type'], 'last_event': events[-1]['type'],
                }, indent=2))

    def attach_history(turn, runtime):
        with connect(turn) as connection:
            history = connection.execute('SELECT read_agent_task_followup(%s,%s)',
                (turn['task'], turn['token'])).fetchone()[0]
        runtime.task_followup_candidate = history.get('source')
        runtime.task_content_groups = history.get('other_groups', [])
        async def read_root(root):
            with connect(turn) as connection:
                return connection.execute('SELECT read_agent_content_followup(%s,%s,%s)',
                    (turn['task'], turn['token'], root)).fetchone()[0]['source']
        runtime.read_content_root = read_root
        async def transfer(candidate, observation, payload):
            with connect(turn) as connection:
                return adopt(connection, turn, candidate, observation, payload)
        runtime.task_followup_adopt = transfer

    async def assistant_reply(turn, parts, text, tool_calls=None):
        async def model(**kwargs):
            yield StreamChunk(content=text[:19])
            yield StreamChunk(content=text[19:])
            if tool_calls:
                yield StreamChunk(tool_calls=[ToolCallDelta(index=i, id=c['id'], name=c['function']['name'],
                    arguments_delta=c['function']['arguments']) for i,c in enumerate(tool_calls)])
        runtime, prepared, handler, request = context(turn, parts)
        attach_history(turn, runtime)
        if tool_calls:
            from services.skills.selection import SkillSelection
            from tests.test_task_execution_original_skills import OriginalSource, original_runtime
            skill, = [part for part in record['messages'][0]['content'] if part['type'] == 'skill_step']
            if not os.getenv('TASK_ORIGINAL_SKILLS_EXPORT'):
                pytest.skip('Local copy of pinned original Skill is required')
            pinned = SkillSelection(skill_id='reference-image-prompts', revision=skill['revision'])
            runtime.skill_runtime = original_runtime(OriginalSource(), turn_id=runtime.turn_id)
            await runtime.skill_runtime.initialize(selection=pinned)
            assert (await runtime.skill_runtime.activate_manual(pinned))['ok']
        sink, blocks, _ = await run_content_loop(runtime, prepared, handler, request, model)
        group, = co.catalog(runtime.task_execution_state)
        shown, = [block for block in blocks if block['type'] == 'text']
        assert shown['content_artifact_id'] == group['artifact_id']
        assert shown['text'] == sink.text == text
        handler._execute_tool_calls.assert_not_awaited()
        return ([part.model_dump(mode='json', exclude_none=True)
                 for part in build_content_parts(blocks, fallback_text='')], group, runtime.task_execution_state)

    async def choose(turn, parts):
        runtime, prepared, handler, request = context(turn, parts)
        attach_history(turn, runtime)

        async def model(**kwargs):
            # A local stand-in chooses only from the catalog actually exposed this round.
            # Neither the original tool calls nor manually prepared source ranges are inputs.
            facts = json.loads(kwargs['messages'][-1]['content'].split('\n')[-1])
            question = parts[0].text
            override = None
            if '旧第四' in question:
                group, = facts['older_content_objects']
                new_group, = facts['previous_content_objects']
                image, = new_group['uploads']
                override = image['reference']
            elif '笔袋' in question:
                group, = [row for row in facts['previous_content_objects'] + facts.get('older_content_objects', [])
                          if '笔袋' in row['title']]
            else:
                group, = facts['previous_content_objects']
            index = 2 if '第二' in question else 4
            indices = [item['item_index'] for item in group['items'] if not item.get('image_status')
                       ] if '剩' in question or '其他三个' in question else [index]
            actions = []
            for idx in indices:
                selected = dict(group['items'][idx - 1]['content_source'])
                if override:
                    selected['image_override'] = [override]
                if '只改第二' in question:
                    tool = co.SAVE
                    args = {'base': selected, 'updates': [{'item_index': idx, 'item': {'body': revised_body}}]}
                else:
                    tool = 'generate_image'
                    args = {'content_source': selected}
                actions.append(ToolCallDelta(index=len(actions), id=f'select-{idx}', name=tool, arguments_delta=json.dumps(args)))
            yield StreamChunk(tool_calls=actions)
        with pytest.raises(FollowupRestart):
            await run_content_loop(runtime, prepared, handler, request, model)
        with connect(turn) as connection:
            checkpoint = connection.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                (turn['task'],)).fetchone()[0]
        runtime, prepared, handler, request = context(turn, parts)
        runtime.checkpoint_base = checkpoint
        runtime.task_execution_state = state = TaskState.model_validate(checkpoint['_task_execution'])
        runtime.committed_task_execution_revision = state.revision
        if 'skill_runtime' in checkpoint:
            from tests.test_task_execution_original_skills import OriginalSource, original_runtime
            runtime.skill_runtime = original_runtime(OriginalSource(), turn_id=runtime.turn_id, task_state=state)
            await runtime.skill_runtime.initialize(checkpoint['skill_runtime'])
        runtime.task_user_changes = restore(checkpoint, root_task_id=str(state.root_task_id), owner_task_id=turn['task'])
        runtime._steer_messages.extend(item.message for item in runtime.task_user_changes.items if not item.delivered)
        restore_plan(runtime, checkpoint)
        prepared.messages = copy.deepcopy(checkpoint['messages'])

        async def done(**kwargs):
            yield StreamChunk(content='图片任务已受理。')

        await run_content_loop(runtime, prepared, handler, request, done)
        return runtime, prepared

    try:
        def advance(old, text, reply=None):
            return new_turn(content_db, old=old, text=text, reply=reply or [], preserve_checkpoint=True)[1:3]

        # Re-open the archived, unindexed answer as a separate conversation. Only its
        # actual message id enters the fallback; no ranges, slots or materials are supplied.
        unindexed = seed(content_db)
        upload(unindexed, initial['content'][0]['text'], image=ImagePart.model_validate(original))
        archived_parts = (record['messages'][0]['content'] if sample == 'skill' else capture['draft']['content'])
        historical, historical_id = advance(unindexed, '用第四条做图', archived_parts)
        rr, pp, hh, qq = context(historical, [TextPart(text='用第四条做图')])
        hh.db = ScopedDatabaseClient(database, DatabaseScope(historical['user'], None, DatabaseAccessKind.RUNTIME))
        await execute(rr, pp, hh, qq, [call(co.SAVE, {'continue_execution': True,
            'message_source': {'message_id': historical_id}}, 'select-original-reply')])
        assert json.loads(pp.messages[-1]['content'])['ok'], pp.messages[-1]['content']
        recovered, = co.catalog(rr.task_execution_state)
        recovered_item = co.load(rr.task_execution_state, ref(recovered, 4))[2]
        assert hashlib.sha256(recovered_item.body.encode()).hexdigest() == expected_fourth
        assert recovered_item.materials[0].reference.message_id == unindexed['message']
        hh._execute_tool_calls.assert_not_awaited()
        original_reply, original_group, original_state = await assistant_reply(f, upload(
            f, initial['content'][0]['text'], image=ImagePart.model_validate(original)), visible, mixed)
        bodies = [co.load(original_state, ref(original_group, i))[2].body
                  for i in range(1, len(original_group['items']) + 1)]
        assert len(bodies) == (6 if sample == 'skill' else 4)
        assert hashlib.sha256(bodies[3].encode()).hexdigest() == expected_fourth
        assert ('## 负面提示词' in bodies[3]) == (sample == 'skill')
        assert all(item['materials'][0]['reference']['message_id'] == f['message'] for item in original_group['items'])

        question = turns[0]['input']['content'][0]['text']
        fourth, _ = advance(f, question, original_reply)
        _, after = await choose(fourth, [TextPart(text=question)])
        assert submitted, [m.get('content','')[:400] for m in after.messages if m['role'] == 'tool'][-5:]
        await publish(fourth, submitted, [bodies[3]], old_path, '1:1')
        change = '只改第二条，主色改成深蓝，保留原有配图和规格。'
        edit_turn, _ = advance(fourth, change)
        revised_body = bodies[1].replace('粉', '蓝') if '粉' in bodies[1] else bodies[1] + '\n主色改为深蓝。'
        revised, _ = await choose(edit_turn, [TextPart(text=change)])
        changed, = co.catalog(revised.task_execution_state)
        assert changed['object_key'] == original_group['object_key'] and changed['revision'] == 2
        updated = [co.load(revised.task_execution_state, ref(changed, i))[2] for i in range(1,len(bodies)+1)]
        assert [item.body for item in updated] == [bodies[0], revised_body, *bodies[2:]]
        assert [item['materials'] for item in changed['items']] == [item['materials'] for item in original_group['items']]
        last_turn = edit_turn
        if sample == 'ordinary':
            remaining = turns[1]['input']['content'][0]['text']
            last_turn, _ = advance(edit_turn, remaining)
            await choose(last_turn, [TextPart(text=remaining)])
            await publish(last_turn, submitted[1:], [updated[i].body for i in (0,1,2)], old_path, '1:1')

        new_question = '参考这次上传的新图，写四条全新的笔袋方案。'
        writer, _ = advance(last_turn, new_question)
        new_image = ImagePart(name='新产品.png', workspace_path=new_path, url='https://local.invalid/' + new_path)
        fence = chr(96)*3
        new_text = '\n'.join(f'### 笔袋 {i}｜新款\n{fence}text\n竖版笔袋 {i}，输出比例：3:4。\n{fence}' for i in range(1,5))
        new_reply, new_group, _ = await assistant_reply(writer, upload(writer, new_question, image=new_image), new_text)
        assert new_group['object_key'] != changed['object_key']
        assert all(item['materials'][0]['reference']['message_id'] == writer['message'] for item in new_group['items'])
        assert new_group['items'][3]['options']['aspect_ratio'] == '3:4'
        swap = '用新图做旧第四条，规格照旧。'
        replacement_turn, _ = advance(writer, swap, new_reply)
        before = len(submitted)
        resumed, _ = await choose(replacement_turn, [TextPart(text=swap)])
        assert str(resumed.task_execution_state.root_task_id) == f['task']
        assert co.catalog(resumed.task_execution_state) == [changed]
        await publish(replacement_turn, submitted[before:], [bodies[3]], new_path, '1:1')
        assert len(submitted) == len(provider_requests) == before + 1
        new_command = '把笔袋第四条做成图片。'
        fresh, _ = advance(replacement_turn, new_command)
        fresh_runtime, _ = await choose(fresh, [TextPart(text=new_command)])
        assert str(fresh_runtime.task_execution_state.root_task_id) == writer['task']
        await publish(fresh, submitted[before+1:], ['竖版笔袋 4，输出比例：3:4。'], new_path, '3:4')
        assert len(provider_requests) == before + 2
    finally:
        await client._client.aclose()
        database.pool.close()


@pytest.mark.asyncio
async def test_tool_argument_failure_checkpoint_survives_actor_replacement(content_db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from psycopg.types.json import Jsonb
    from services.conversation_commands import SafePoint
    from services.handlers.chat import tool_argument_repairs as repairs
    from services.handlers.chat.execution_engine import _run_loop
    from services.handlers.chat.execution_sink import CollectingExecutionSink
    from services.handlers.chat.stream_session import StreamTotals
    from services.task_execution.pending_batch import pending_calls
    from tests.test_chat_tool_argument_repairs import error_code, setup

    facts = seed(content_db)
    monkeypatch.setattr('services.handlers.chat.execution_engine.compact_tool_context', AsyncMock())

    class Interrupted(Exception):
        pass

    crash_at_next_validated_batch = False

    async def checkpoint(point, payload):
        with connect(facts) as connection:
            result = connection.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (facts['task'], facts['token'], point.value, Jsonb(payload))).fetchone()[0]
        assert result['outcome'] == 'saved'
        if crash_at_next_validated_batch and point == SafePoint.BEFORE_TOOL:
            raise Interrupted
        return result

    def owner():
        runtime, prepared, handler, request = setup(checkpoint)
        runtime.task_id, runtime.turn_id, runtime.conversation_id = facts['task'], facts['turn'], facts['conv']
        runtime.task_bootstrap = None
        request = replace(request, task_id=facts['task'], conversation_id=facts['conv'], user_id=facts['user'],
                          context_anchor=SimpleNamespace(input_message_id=UUID(facts['message'])))
        return runtime, prepared, handler, request

    runtime, prepared, handler, request = owner()
    for number in range(2):
        await execute(runtime, prepared, handler, request, [call('web_search', {f'invalid{number}': True},
                                                                 f'miss-{number}')])
    crash_at_next_validated_batch = True
    final = call('web_search', {'query': 42}, 'last-miss')
    with pytest.raises(Interrupted):
        await execute(runtime, prepared, handler, request, [final])
    handler._execute_tool_calls.assert_not_awaited()

    previous_token = facts['token']
    facts['token'] = str(uuid4())
    with psycopg.connect(content_db) as connection:
        connection.execute('UPDATE tasks SET execution_token=%s WHERE id=%s', (facts['token'], facts['task']))
    with connect(facts) as connection:
        lost = connection.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
            (facts['task'], previous_token, 'before_model', Jsonb({'messages': []}))).fetchone()[0]
        assert lost['outcome'] == 'ownership_lost'
        loaded = connection.execute('SELECT load_generation_checkpoint(%s,%s)',
            (facts['task'], facts['token'])).fetchone()[0]
        assert loaded['outcome'] == 'loaded' and loaded['safe_point'] == 'before_tool'
        saved = loaded['state']
        assert error_code(saved['messages'], 'last-miss') == repairs.EXHAUSTED
        assert not pending_calls(saved['messages'])[0]

    crash_at_next_validated_batch = False
    restarted, prepared, handler, request = owner()
    restarted.checkpoint_base = saved
    prepared.messages = copy.deepcopy(saved['messages'])
    resumed_blocks = copy.deepcopy(saved['content_blocks'])
    sample = AsyncMock(side_effect=AssertionError('exhausted target must not sample again'))
    monkeypatch.setattr('services.handlers.chat.execution_engine._read_turn', sample)
    await _run_loop(
        prepared=prepared, runtime=restarted, request=request, handler=handler,
        sink=CollectingExecutionSink(), totals=StreamTotals(), blocks=resumed_blocks,
        cancellation_event=restarted.cancellation_event,
    )
    assert resumed_blocks[-1]['text'] == repairs.STOP
    sample.assert_not_awaited()
    assert error_code(prepared.messages, 'last-miss') == repairs.EXHAUSTED
    assert repairs.stopped(restarted, request)
    assert list(repairs.read(restarted).counts.values()) == [3]
    handler._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('protocol',['legacy','semantic'])
async def test_confirmed_sibling_has_an_independent_slot_and_preserves_previous_dispatch_fence(content_db, protocol):
    from dataclasses import replace
    from types import SimpleNamespace
    from uuid import uuid4
    from psycopg.types.json import Jsonb

    from schemas.message import TextPart
    from services.task_execution.item_confirmation import slot
    from services.task_execution.model_directed import record_calls
    from services.task_execution.reducer import digest
    from services.tools import ToolCall
    from services.tools.catalog import build_capability_catalog

    runtime, prepared, handler, request = case()
    prepared.content_controls_available = True
    user_text = '写三条视频脚本。第1条直接生成视频，第2条和第3条分别等我确认。'
    request = replace(request, content=[TextPart(text=user_text)])
    draft = {'title': '三条短片', 'items': [{'title': str(i), 'body': f'视频脚本{i}'} for i in range(1, 4)]}
    await execute(runtime, prepared, handler, request, [call(co.SAVE, {'document': draft, 'confirmation':{'tool':'generate_video','wait_for':[2,3]}}, 'save')])
    state = runtime.task_execution_state
    row, = co.catalog(state)
    registry = build_capability_catalog()
    first = ToolCall('first', 'generate_video', {'prompt': '视频脚本1'})
    second = ToolCall('second', 'generate_video', {'prompt': '视频脚本2'})
    first_slot = slot(state, first.name, ref(row, 1))
    second_slot = slot(state, second.name, ref(row, 2))
    state = record_calls(state, runtime.task_bootstrap, [first], registry, media_slots={first.call_id: first_slot})
    from services.task_execution.reducer import reserve_operation, record_operation
    first_binding = state.call_bindings[-1]
    state, operation, _ = reserve_operation(state, expected_revision=state.revision,
        step_id=first_binding.step_id, capability='platform.generate_video', effect_key='video:first',
        effect_version=1, arguments={'prompt': '视频脚本1'}, owner_task_id=runtime.task_id, invocation_id=first.call_id)
    state = state.model_copy(update={'operations': (operation.model_copy(update={'tool_name': first.name}),)})
    state = record_operation(state, operation.id, owner_task_id=runtime.task_id,
                             status='accepted', receipt_ref=f'task:{uuid4()}')
    approved_id = str(uuid4())
    next_state = record_calls(state, runtime.task_bootstrap, [second], registry,
        input_sha256=digest([approved_id]), media_slots={second.call_id: second_slot})
    assert next_state.call_bindings[-1].step_id != first_binding.step_id
    assert len(next_state.operations) == 1
    persisted = next_state.model_dump(mode='json')
    checkpoint = {
        '_task_direct_seen': [approved_id],
        '_task_user_changes': {'items': [{'event_id': approved_id, 'message': '确认第2条', 'delivered': True}]},
    }
    if protocol=='semantic':
        import hashlib
        message='第2条我确认了，可以开始做了'
        checksum=hashlib.sha256(message.encode()).hexdigest()
        checkpoint['_task_user_changes']['items'][0].update(message=message,
            owner_task_id=str(runtime.task_id),message_sha256=checksum)
        artifact,record,_=co._load_record(state,ref(row,1))
        def binding(index):
            return {'artifact_id':artifact.id,'object_key':record.object_key,'revision':record.revision,
                    'tool':'generate_video','item_index':index}
        checkpoint['_media_decisions_v1']={'version':1,'items':[{
            'event_id':approved_id,'owner_task_id':str(runtime.task_id),'message_sha256':checksum,
            'artifact_id':artifact.id,'object_key':record.object_key,'revision':record.revision,
            'tool':'generate_video','approved_items':[2]}], 'bindings':{'first':binding(1),'second':binding(2)}}
    with psycopg.connect(content_db) as db:
        def current(checkpoint):
            return db.execute('SELECT agent_task_direct_operation_current(%s,%s,%s)',
                (Jsonb(persisted), Jsonb(checkpoint), operation.id)).fetchone()[0]

        assert db.execute('SELECT agent_task_direct_records_valid(%s)', (Jsonb(persisted),)).fetchone()[0]
        assert db.execute("SELECT agent_media_confirmed_index('确认第2条')").fetchone()[0] == 2
        assert db.execute('SELECT agent_task_direct_input_hash(%s)', (Jsonb(checkpoint),)).fetchone()[0] == digest([approved_id])
        assert current(checkpoint)
        if protocol=='semantic':
            assert db.execute('SELECT agent_media_decision_items(%s,%s,%s)',
                (Jsonb(persisted),Jsonb(checkpoint),approved_id)).fetchone()[0]==[2]
            for field in ('tool','approved_items','artifact_id','revision','object_key','event_id','owner_task_id','message_sha256'):
                changed=copy.deepcopy(checkpoint)
                del changed['_media_decisions_v1']['items'][0][field]
                assert db.execute('SELECT agent_media_decision_items(%s,%s,%s)',
                    (Jsonb(persisted),Jsonb(changed),approved_id)).fetchone()[0]==[],field
                assert not current(changed),field
            for field,value in [('artifact_id','unknown'),('revision',record.revision+1),
                                ('tool','generate_image'),('owner_task_id',str(uuid4())),('message_sha256','0'*64)]:
                changed=copy.deepcopy(checkpoint)
                changed['_media_decisions_v1']['items'][0][field]=value
                assert not current(changed),field
            for field,value in [('artifact_id','unknown'),('revision',record.revision+1),('item_index',2)]:
                changed=copy.deepcopy(checkpoint)
                changed['_media_decisions_v1']['bindings']['first'][field]=value
                assert not current(changed),field
            changed=copy.deepcopy(checkpoint)
            changed['_media_decisions_v1']['version']=99
            assert not current(changed)
        changed = copy.deepcopy(checkpoint)
        changed['_task_user_changes']['items'][0]['message'] = '取消上一条，改用新图'
        assert not current(changed)
        changed = copy.deepcopy(checkpoint)
        changed['_task_user_changes']['items'][0]['message'] = '确认第3条'
        assert not current(changed)
        changed = copy.deepcopy(checkpoint)
        changed['_task_user_changes']['items'][0]['attachments'] = [{}]
        assert not current(changed)
        tampered = copy.deepcopy(persisted)
        tampered['call_bindings'][-1]['media_slot'] = 'object-' + '0' * 32 + ':2'
        assert not db.execute('SELECT agent_task_direct_records_valid(%s)', (Jsonb(tampered),)).fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('writing_method', [False, True, 'untitled'], ids=['ordinary', 'reference-method', 'untitled-method'])
async def test_real_failed_plain_reply_is_committed_and_selected_by_number_in_a_new_turn(content_db, monkeypatch, tmp_path, writing_method):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from services.adapters.types import StreamChunk
    from services.handlers.chat.outcome_builder import build_content_parts
    from services.task_execution.content_delivery import KEY
    from schemas.message import TextPart, ImagePart
    from psycopg.types.json import Jsonb
    from PIL import Image
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from tests.test_content_objects import run_content_loop
    data = json.loads(Path(__file__).with_name('fixtures').joinpath('chat_skill_failures_20261122.json').read_text())
    if writing_method:
        from tests.test_skill_delivery_reliability import reference_document
        authored = reference_document(2)
        if writing_method == 'untitled':
            authored.pop('title')
            authored['items'][1].pop('title')
            authored['items'][1]['blocks'][0].pop('title')
        authored['items'][0]['options'] = {'aspect_ratio': '1:1', 'resolution': '1K'}
        authored['items'][1]['options'] = {'aspect_ratio': '3:4', 'resolution': '2K'}
        from services.task_execution.content_blocks import render_plan
        current = co.ContentDocument.model_validate({**authored, 'version': 3, 'text_format':'markdown_complete_v1'})
        data['plan']['response'] = co.render(current)
        expected_prompts = [render_plan(current,item) for item in current.items]
        data['plan']['expected_items'] = authored['items']
        data['plan']['selection'] = '按刚才保存的第二个方案生成一张图片，原文、参考图和各项规格保持不变。'
    selected_indices = (2,) if writing_method else (1, 3)
    first = seed(content_db)
    async def checkpoint(point, payload):
        with connect(first) as c:
            if '_task_execution' in payload:
                return save(c, first, payload, expected=payload.get('_task_execution_expected_revision', 0))
            return c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (first['task'], first['token'], point.value, Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]
    r, p, h, q = case(checkpoint)
    h.db = IdentityDB(first["user"], None)
    r.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(first['task']), conversation_id=UUID(first['conv']),
        actor_user_id=UUID(first['user']), input_message_id=UUID(first['message']), original_goal=data['plan']['user_text'],
        execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id': first['user']}))
    r.task_id, r.turn_id, r.conversation_id = first['task'], first['turn'], first['conv']
    if writing_method:
        from tests.test_skill_delivery_reliability import attach_writing_method
        await attach_writing_method(r)
        # Seed the previous authoring contract; the next turn uses current code
        # to load the persisted numbered draft and prepare the image request.
        p.legacy_tool_argument_fixture = True
    p.execution_context = replace(p.execution_context, actor_user_id=first['user'], workspace_owner_id=first['user'],
        task_id=first['task'], conversation_id=first['conv'])
    q = replace(q, task_id=first['task'], conversation_id=first['conv'], user_id=first['user'],
        content=[TextPart(text=data['plan']['user_text']), ImagePart(name='product.png', workspace_path='product.png')],
        context_anchor=SimpleNamespace(input_message_id=first['message'], base_revision=0))
    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    monkeypatch.setattr(get_settings(), 'chat_image_async_enabled', True)
    files = FileExecutor(str(tmp_path), first['user'], None)
    Image.new('RGB', (360, 360), 'white').save(files.resolve_safe_path('product.png'))
    with psycopg.connect(content_db) as c:
        c.execute("UPDATE messages SET status='completed',context_revision=0,turn_id=%s,content=%s WHERE id=%s",
                  (first['turn'], Jsonb([value.model_dump(mode='json') for value in q.content]), first['message']))
    q.params['_ecom_workflow'] = {'intent':'write', 'request_context':{'reference_usage':'input'}}  # Frozen coordinator output; enters below execute_chat.
    author_samples = []
    async def model(**kwargs):
        author_samples.append(kwargs)
        if writing_method:
            from tests.test_prompt_items_delivery import delivery_chunks
            for chunk in delivery_chunks(authored):
                yield chunk
        else:
            yield StreamChunk(content=data['plan']['response'])
            yield StreamChunk(finish_reason='stop')
    if not writing_method:
        from tests.legacy_content_fixtures import stage_legacy_response
        await stage_legacy_response(r,p,q,data['plan']['response'])
        expected_prompts = [item['body'] for item in data['plan']['expected_items']]
    _, blocks, totals = await run_content_loop(r, p, h, q, model)
    assert len(author_samples) == (1 if writing_method else 0)
    part, = build_content_parts(blocks, fallback_text=totals.text)
    assert part.text == data['plan']['response']
    before = r.task_execution_state
    closed = end_candidate(before)
    payload = copy.deepcopy(r.checkpoint_base)
    payload.update(_task_execution=closed.model_dump(mode='json'), _task_execution_expected_revision=before.revision)
    with connect(first) as c:
        assert save(c, first, payload, expected=before.revision)['outcome'] == 'saved'
        stored = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (first['task'],)).fetchone()[0]
        assert stored[KEY]['phase'] == 'committed'
        assert stored[KEY]['projection_source'] == ('tool' if writing_method else 'visible_text')
    _, second, source, _, _ = new_turn(content_db, old=first, text=data['plan']['selection'])
    original = TaskState.model_validate(source['state'])
    row, = co.catalog(original)
    assert row['artifact_id'] == part.content_artifact_id
    assert len(row['items']) == len(data['plan']['expected_items'])
    def selected_source(index):
        result={'artifact_id': row['artifact_id'], 'item_index': index}
        if writing_method:
            result['block_ids']=[b['block_id'] for b in row['shared_blocks']]+[b['block_id'] for b in row['items'][index-1]['blocks']]
        return result
    for index in selected_indices:
        arguments, _ = co.compile_input(original, 'generate_image', {}, {**selected_source(index), 'sha256': row['sha256']})
        assert arguments['prompt'] == expected_prompts[index-1]
        assert arguments['references'][0]['message_id'] == first['message']
    # Reading the next-turn catalog must not transfer ownership or spend credits.
    with connect(second) as c:
        assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',
                             (first['task'],)).fetchone()[0]) == first['task']
        assert c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s', (second['task'],)).fetchone()[0] == 0
    h._execute_tool_calls.assert_not_awaited()
    # The real transfer must capture the initiating user input. Its original
    # two-item selection then resumes before *any* new model sample.
    from services.task_execution.followup import FollowupRestart
    from services.task_execution.user_changes import restore
    from services.task_execution.image_resources import create_resolver
    from services.tools.catalog import build_capability_catalog
    from core.local_db import LocalDBClient
    from core.db_scope import DatabaseScope, DatabaseAccessKind, ScopedDatabaseClient
    from unittest.mock import AsyncMock
    async def next_checkpoint(point, payload):
        with connect(second) as c:
            if '_task_execution' in payload:
                return save(c, second, payload, expected=payload['_task_execution_expected_revision'])
            return c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (second['task'], second['token'], point.value, Jsonb({**payload, 'safe_point': point.value}))).fetchone()[0]
    r2, p2, h2, q2 = case(next_checkpoint)
    h2.db = IdentityDB(second["user"], None)
    r2.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(second['task']), input_message_id=UUID(second['message']))
    r2.task_id, r2.turn_id, r2.conversation_id = second['task'], second['turn'], second['conv']
    p2.execution_context = replace(p.execution_context, task_id=second['task'])
    p2.content_controls_available = True
    from services.tools.catalog import build_tool_catalog
    p2.core_tools.append(build_tool_catalog().require('generate_image').to_schema())
    p2.messages = [{'role': 'user', 'content': data['plan']['selection']}]
    with connect(second) as c:
        base_revision = c.execute('SELECT base_context_revision FROM tasks WHERE id=%s', (second['task'],)).fetchone()[0]
    q2 = replace(q, task_id=second['task'], content=[TextPart(text=data['plan']['selection'])],
                 context_anchor=SimpleNamespace(input_message_id=second['message'], base_revision=base_revision))
    q2 = replace(q2, params={**q.params, '_ecom_workflow':{'intent':'execute_saved'}})
    r2.task_followup_candidate = source
    async def transfer(candidate, observation, payload):
        with connect(second) as c:
            return adopt(c, second, candidate, observation, payload)
    r2.task_followup_adopt = transfer
    async def no_selection_rewrite(**kwargs):
        from services.adapters.types import ToolCallDelta
        offered = next(t['function']['parameters'] for t in kwargs['tools'] if t['function']['name']=='generate_image')
        assert 'content_source' in offered['properties']
        assert 'draft' not in offered['properties']
        yield StreamChunk(tool_calls=[ToolCallDelta(index=i,id=f'select-{index}',name='generate_image',
            arguments_delta=json.dumps({'content_source':selected_source(index)})) for i,index in enumerate(selected_indices)])
        yield StreamChunk(finish_reason='tool_calls')
    with pytest.raises(FollowupRestart):
        await run_content_loop(r2, p2, h2, q2, no_selection_rewrite)
    with connect(second) as c:
        checkpoint = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (second['task'],)).fetchone()[0]
    r2.task_execution_state = TaskState.model_validate(checkpoint['_task_execution'])
    if writing_method:
        from tests.test_skill_runtime import state as skill_state
        restored_skills = skill_state(r.skill_runtime.source, turn_id=r2.turn_id,
            task_execution_state=r2.task_execution_state,
            platform_tool_names={'generate_image', 'file_search'}, authorized_tool_names={'generate_image', 'file_search'})
        await restored_skills.initialize(checkpoint['skill_runtime'])
        r2.skill_runtime = restored_skills
    r2.committed_task_execution_revision = r2.task_execution_state.revision
    r2.checkpoint_base = checkpoint
    r2.task_followup_candidate = None
    r2.task_user_changes = restore(checkpoint, root_task_id=first['task'], owner_task_id=second['task'])
    r2._steer_messages.extend(item.message for item in r2.task_user_changes.items if not item.delivered)
    p2.messages = copy.deepcopy(checkpoint['messages'])
    database = LocalDBClient(psycopg.conninfo.make_conninfo(content_db, user='everydayai'), min_size=1, max_size=4)
    h2.db = ScopedDatabaseClient(database, DatabaseScope(second['user'], None, DatabaseAccessKind.RUNTIME))
    h2._actor_runtime = r2
    r2.task_image_resource_resolver = create_resolver(h2, q2, p2.execution_context)
    r2.task_operation_store = SimpleNamespace(registry=build_capability_catalog())
    selected = []
    class DispatchBoundary(BaseException):
        pass
    async def submit(batch, *args, **kwargs):
        for raw in batch:
            native = json.loads(raw['arguments'])
            index = native['source_prompt']['content_object']['source']['item_index']
            assert native['prompt'] == expected_prompts[index-1]
            assert native['references'][0]['message_id'] == first['message']
            assert native['references'][0]['content_index'] == 1
            assert native['mode'] == 'image_to_image'
            if writing_method:
                assert native['aspect_ratio'] == '3:4' and native['resolution'] == '2K'
                assert native['prompt'] != expected_prompts[0]
                assert '禁止变形、禁止水印' in native['prompt']

            selected.append(index)
        raise DispatchBoundary()
    h2._execute_tool_calls.side_effect = submit
    async def no_rewrite(**kwargs):
        raise AssertionError('The numbered selection was already made before the transfer')
        yield
    try:
        with pytest.raises(DispatchBoundary):
            await run_content_loop(r2, p2, h2, q2, no_rewrite)
        assert sorted(selected) == list(selected_indices)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_three_long_chinese_drafts_commit_and_restore_under_original_database_guards(content_db):
    """53KB+ is valid text, not a reason to discard two of three authored drafts."""
    f = seed(content_db)
    async def checkpoint(point, payload):
        with connect(f) as connection:
            return save(connection, f, payload, expected=payload.get('_task_execution_expected_revision', 0))
    r, p, h, q = case(checkpoint)
    r.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(f['task']), conversation_id=UUID(f['conv']),
        actor_user_id=UUID(f['user']), input_message_id=UUID(f['message']),
        execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id': f['user']}))
    r.task_id, r.conversation_id, r.turn_id = f['task'], f['conv'], f['turn']
    p.execution_context = replace(p.execution_context, actor_user_id=f['user'], workspace_owner_id=f['user'],
        conversation_id=f['conv'], task_id=f['task'])
    q = replace(q, user_id=f['user'], conversation_id=f['conv'], task_id=f['task'])
    draft = {'title': '三套完整长稿', 'items': [
        {'title': f'第{i}套', 'body': ('完整中文正文'*1000)+str(i)} for i in range(1, 4)]}
    blocks = await execute(r, p, h, q, [call(co.SAVE, {'document': draft}, 'long-chinese-drafts')])
    with connect(f) as connection:
        payload = connection.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s', (f['task'],)).fetchone()[0]
        assert connection.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s', (f['task'],)).fetchone()[0] == 0
    state = TaskState.model_validate(payload['_task_execution'])
    row, = co.catalog(state)
    assert len(row['items']) == 3
    assert len(state.artifacts[0].inline_text.encode()) > 50_000
    for i in (1, 2, 3):
        assert co.load(state, {'artifact_id': row['artifact_id'], 'item_index': i})[2].body == draft['items'][i-1]['body']
    assert blocks[-1]['content_delivery_final']
    assert all(item['body'] in blocks[-1]['text'] for item in draft['items'])
    assert not state.operations
    h._execute_tool_calls.assert_not_awaited()


def test_content_blocks_migration_roundtrip_preserves_existing_policy_and_permissions(content_db):
    """Only the admitted artifact versions change; reverse/forward preserves guards."""
    from pathlib import Path
    from psycopg.types.json import Jsonb
    root = Path(__file__).parents[1] / 'migrations'
    fixture = {'model_directed': True,
        'call_bindings': [{'tool_name': 'save_task_text', 'step_id': 'saved'}],
        'steps': [{'id': 'saved', 'capability': 'task.text.save'}],
        'artifacts': [{'step_id': 'saved', 'kind': 'text', 'validations': ['content.object.v3']}]}
    query = """SELECT oid::regprocedure::text,prosrc,proacl::text,proowner,prosecdef,proconfig
        FROM pg_proc WHERE oid IN (
        'public.agent_task_content_record_projection(jsonb)'::regprocedure,
        'public.read_agent_content_followup(uuid,uuid,uuid)'::regprocedure,
        'public.agent_task_direct_records_valid(jsonb)'::regprocedure,
        'public.agent_media_decision_items(jsonb,jsonb,text)'::regprocedure,
        'public.agent_media_slot_proof_valid(jsonb,jsonb,jsonb)'::regprocedure,
        'public.adopt_agent_task_followup(uuid,uuid,uuid,bigint,text,jsonb,jsonb)'::regprocedure)
        ORDER BY oid"""
    with psycopg.connect(content_db) as c:
        before = c.execute(query).fetchall()
        def admitted(tag):
            value = copy.deepcopy(fixture)
            value['artifacts'][0]['validations'] = [tag]
            return c.execute('SELECT agent_task_content_record_projection(%s)', (Jsonb(value),)).fetchone()[0]
        assert admitted('content.object.v3') is not None
        assert admitted('content.object.v2') is not None
        assert admitted('content.object.v4') is None
        c.execute((root / 'rollback/390_agent_content_block_records_rollback.sql').read_text())
        assert admitted('content.object.v3') is None
        assert admitted('content.object.v2') is not None
        c.execute((root / '390_agent_content_block_records.sql').read_text())
        assert c.execute(query).fetchall() == before
        assert admitted('content.object.v3') is not None


@pytest.mark.asyncio
async def test_untitled_plain_text_is_atomic_and_executable_after_postgres_restore(content_db):
    f=seed(content_db)
    async def checkpoint(point,payload):
        with connect(f) as c:return save(c,f,payload,expected=payload.get('_task_execution_expected_revision',0))
    r,p,h,q=case(checkpoint)
    r.task_bootstrap=replace(r.task_bootstrap,task_id=UUID(f['task']),conversation_id=UUID(f['conv']),
        actor_user_id=UUID(f['user']),input_message_id=UUID(f['message']),
        execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id':f['user']}))
    r.task_id,r.conversation_id,r.turn_id=f['task'],f['conv'],f['turn']
    p.execution_context=replace(p.execution_context,actor_user_id=f['user'],workspace_owner_id=f['user'],
        conversation_id=f['conv'],task_id=f['task'])
    q=replace(q,user_id=f['user'],conversation_id=f['conv'],task_id=f['task'])
    text='  产品30cm，主体占画面三分之二。\r\n- 保留缝线。\r\n- 禁止水印。'
    blocks=await execute(r,p,h,q,[call(co.SAVE,{'text':text},'plain-untitled')])
    with connect(f) as c:
        payload=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(f['task'],)).fetchone()[0]
        assert c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(f['task'],)).fetchone()[0]==0
    restored=TaskState.model_validate(payload['_task_execution'])
    row,=co.catalog(restored)
    _,doc,item=co.load(restored,{'artifact_id':row['artifact_id'],'plan_id':row['items'][0]['plan_id']})
    assert doc.title is None and item.title is None and item.blocks[0].title is None
    assert blocks[-1]['text']==text and blocks[-1]['content_delivery_final']
    assert payload['_task_execution']['artifacts']
    assert doc.text_format=='markdown_complete_v1'
    native,_=co.compile_input(restored,'generate_image',{},
        {**ref(row),'block_ids':[item.blocks[0].id]})
    assert native['prompt']==text and native['mode']=='text_to_image' and not native['references']
    assert not restored.operations
    h._execute_tool_calls.assert_not_awaited()
