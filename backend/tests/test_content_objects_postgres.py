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
        for migration in ('347_agent_task_image_reconciliation','351_agent_task_effect_results','376_agent_task_image_method_handoff','377_agent_task_content_objects','378_agent_content_followup_groups','380_conversation_steer_attachments','381_agent_media_confirmation_slots','382_agent_semantic_media_confirmations','384_agent_request_resolution','385_agent_saved_content_item_options','386_agent_request_execution_windows','387_agent_followup_window_receipts','388_agent_image_provenance','390_agent_content_block_records','395_agent_followup_evidence','396_agent_task_call_extensions'):
            c.execute((root/f'migrations/{migration}.sql').read_text())
    yield dispatch_db
    with psycopg.connect(dispatch_db) as c:
        c.execute("DELETE FROM conversation_turn_checkpoints WHERE state ? '_task_execution'")
        c.execute('DELETE FROM agent_task_events');c.execute('DELETE FROM agent_task_states');c.execute('SET CONSTRAINTS ALL IMMEDIATE')
        for migration in ('396_agent_task_call_extensions','395_agent_followup_evidence','390_agent_content_block_records','388_agent_image_provenance','387_agent_followup_window_receipts','386_agent_request_execution_windows','385_agent_saved_content_item_options','384_agent_request_resolution','382_agent_semantic_media_confirmations','381_agent_media_confirmation_slots','380_conversation_steer_attachments','378_agent_content_followup_groups','377_agent_task_content_objects','376_agent_task_image_method_handoff','351_agent_task_effect_results','347_agent_task_image_reconciliation'):
            c.execute((root/f'migrations/rollback/{migration}_rollback.sql').read_text())

@pytest.mark.asyncio
@pytest.mark.parametrize('edit', ['body', 'options', 'titles'])
async def test_registered_object_survives_real_new_turn_and_patch_without_new_review(content_db,edit):
    from psycopg.types.json import Jsonb
    from services.task_execution.followup import FollowupRestart
    from services.task_execution.user_changes import restore
    from tests.test_content_objects import run_content_loop

    old,new,source,original,r,p,h,q,user_request = await _saved_turn(content_db)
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
    from uuid import uuid4
    event = {'event_id': str(uuid4()), 'owner_task_id': str(r.task_id),
        'message': message, 'message_sha256': hashlib.sha256(message.encode()).hexdigest(), 'delivered': True}
    r.checkpoint_base['_task_user_changes'] = {'items': [event]}
    r.task_direct_seen = (event['event_id'],)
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
        unseen = {**r.checkpoint_base, '_task_direct_seen': []}
        assert db.execute('SELECT agent_media_decision_items(%s,%s,%s)',
            (Jsonb(state), Jsonb(unseen), event['event_id'])).fetchone()[0] == []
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
        body = '  笔记本，A5竖版比例约1:1.4，保留纸品的标识和边缘。\n输出比例：3:4\n输出分辨率：2K\n不要添加水印。  '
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
        from services.task_execution.request_window import chat_input
        q.context_anchor.base_revision = snapshot['context_revision']
        r._content_delivery_request = q
        r.chat_input_facts = chat_input(r, q, p.execution_context)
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
        prepared = raw['id'] in kwargs.get('prepared_inline_ids', ())
        if kwargs.get('recovery_only'):
            assert interrupted and crashed
            assert prepared == before_reserve
        if kwargs.get('recovery_only') and not prepared:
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
    if inline and not request_followup and q.params['_ecom_workflow']['intent'] == 'edit' and not previous_edit:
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
            assert 'respond_without_execution' in visible and 'resolve_request_target' not in visible
            facts = next(json.loads(message['content'].split('\n')[-1]) for message in reversed(kwargs['messages'])
                         if message.get('role') == 'system' and message.get('content', '').startswith('[Model-directed execution]'))
            assert 'resolution' not in facts['current_request']
            assert original_message in str(facts['current_request'])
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
                assert receipts and seen == (3 if repairs_arguments else 2), [m['content'] for m in kwargs['messages'] if m.get('role')=='tool'][-1][:245]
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
            if request_followup:
                q.context_anchor.base_revision = snapshot['context_revision']
                r._content_delivery_request = q
                r.chat_input_facts = chat_input(r, q, p.execution_context)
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
        expected_rounds = 4 if history_import else 1 if followup else 2 if inline and not repairs_arguments else 3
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
        c.execute((root / 'rollback/395_agent_followup_evidence_rollback.sql').read_text())
        c.execute((root / 'rollback/390_agent_content_block_records_rollback.sql').read_text())
        assert admitted('content.object.v3') is None
        assert admitted('content.object.v2') is not None
        c.execute((root / '390_agent_content_block_records.sql').read_text())
        c.execute((root / '395_agent_followup_evidence.sql').read_text())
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


async def _saved_turn(content_db, *, waiting=False, extra='', request_text=None, draft=None, current=None):
    followup_db=content_db
    f=current or seed(followup_db)
    async def checkpoint(point,payload):
        with connect(f) as c:return save(c,f,payload,expected=payload.get('_task_execution_expected_revision',0))
    r,p,h,q=case(checkpoint)
    r.task_bootstrap=replace(r.task_bootstrap,task_id=UUID(f['task']),conversation_id=UUID(f['conv']),actor_user_id=UUID(f['user']),
        input_message_id=UUID(f['message']),execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id':f['user']}))
    r.task_id=f['task'];r.conversation_id=f['conv'];r.turn_id=f['turn']
    p.execution_context=replace(p.execution_context,actor_user_id=f['user'],workspace_owner_id=f['user'],conversation_id=f['conv'],task_id=f['task'])
    q=replace(q,user_id=f['user'],conversation_id=f['conv'],task_id=f['task']);p.content_controls_available=True
    args={'document':draft or document()}
    if waiting:
        args['confirmation']=dict(tool='generate_image',wait_all=True)
    await execute(r,p,h,q,[call(co.SAVE,args,'first-document')])
    original=co.catalog(r.task_execution_state)[0]
    # The actual end-of-turn reducer closes saved work before the next user turn.
    before=r.task_execution_state
    closed=end_candidate(before)
    cp=copy.deepcopy(r.checkpoint_base);cp['_task_execution']=closed.model_dump(mode='json')
    cp['_task_execution_expected_revision']=before.revision
    with connect(f) as c:assert save(c,f,cp,expected=before.revision)['outcome']=='saved'
    if waiting and current is None:
        with connect(f) as c:
            c.execute("""UPDATE messages SET content='[{"type":"text","text":"保存五稿"}]',status='completed',
                context_revision=1,turn_id=%s WHERE id=%s""",(f['turn'],f['message']))
            c.execute("UPDATE tasks SET execution_mode='serial' WHERE id=%s",(f['task'],))
    user_request = request_text or ('继续原任务，确认生成第二项'+extra if waiting else '继续原任务，修改第二条')
    old,new,source,_,_=new_turn(followup_db,old=f,text=user_request)
    assert co.catalog(TaskState.model_validate(source['state']))==[original]
    return old,new,source,original,r,p,h,q,user_request


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['task', 'document', 'ambiguous_catalog', 'outside', 'wrong_anchor', 'proposal', 'bad_digest', 'wrong_root', 'wrong_version', 'wrong_actor',
    'missing_attempt','missing_reference','changed_args','hidden_pending','wrong_control','duplicate_id'])
async def test_adopt_verified_window(content_db, mode):
    from psycopg.types.json import Jsonb
    from services.task_execution.followup import payload, FollowupObservation
    if mode == 'task':
        from tests.test_model_directed_dispatch_postgres import initial, save as save_direct
        f, _, state, cp, _ = initial(content_db)
        partial = state.model_copy(update={'revision':state.revision+1,'model_rounds_used':2,'status':'partial'})
        with connect(f) as c:
            assert save_direct(c,f,{**cp,'_task_execution':partial.model_dump(mode='json')},expected=0)['outcome']=='saved'
        old,new,source,_,_ = new_turn(content_db,old=f)
    else:
        old,new,source,doc,*_ = await _saved_turn(content_db)
        if mode == 'ambiguous_catalog':
            old,new,source,doc,*_ = await _saved_turn(content_db,current=new)
    with connect(new) as c:
        snap = c.execute('SELECT read_agent_request_context(%s,%s)',(new['task'],new['token'])).fetchone()[0]
        fresh = {'messages':[{'role':'user','content':source['message']}], 'next_model_round':2,
                 '_request_context_v1':snap,'safe_point':'after_tool'}
        if mode == 'wrong_anchor':
            snap['context_revision'] += 1
        if mode not in ('task','document','ambiguous_catalog','wrong_anchor'):
            from services.task_execution.reducer import digest
            calls = [call('generate_image', {'content_source': dict(artifact_id=doc['artifact_id'],
                item_index=55 if mode=='outside' else 2,revision=doc['revision']+int(mode=='wrong_version'))},'registered-second')]
            fresh['_content_response_v1'] = dict(phase='proposed', calls=calls,
                input_revision=digest([new['task'],new['message'],str(snap['context_revision'] or ''),[]]),
                handoff_root_task_id=old['task'] if mode!='wrong_root' else new['task'],
                owner_task_id=new['task'] if mode!='wrong_actor' else old['task'],
                calls_sha256=digest(calls) if mode!='bad_digest' else '0'*64)
            from tests.test_request_window_unification import paired_attempt
            paired_attempt(fresh,calls,owner=new['task'],root=old['task'],revision=fresh['_content_response_v1']['input_revision'],
                           source_sha256=source['source_sha256'],relation='amend')
            attempt=fresh['_task_resume_attempt']
            if mode=='missing_attempt':
                fresh.pop('_task_resume_attempt')
            elif mode=='missing_reference':
                attempt['references']={}
            elif mode=='changed_args':
                fresh['messages'][1]['tool_calls'][0]['function']['arguments']='{}'
            elif mode=='hidden_pending':
                fresh['messages'][1]['tool_calls'].append(dict(id='extra',function=dict(name='file_search',arguments='{}')))
                fresh['messages'].append(dict(role='tool',tool_call_id='extra',content='{"ok":false,"status":"pending_handoff"}'))
            elif mode=='wrong_control':
                attempt['call_id']=calls[0]['id']
            elif mode=='duplicate_id':
                attempt['call_ids']*=2
        c.execute("SELECT save_generation_checkpoint(%s,%s,'after_tool',%s)",(new['task'],new['token'],Jsonb(fresh)))
    obs=FollowupObservation(relation='continue' if mode=='task' else 'amend',evidence=[source['message']])
    merged=payload(source,fresh,task_id=new['task'],turn_id=new['turn'],model_round=2,usage={},observation=obs)
    def transfer():
        with connect(new) as c:
            return adopt(c,new,source,obs.model_dump(mode='json'),merged)['outcome']
    rejected = mode not in ('task','document','proposal')
    if rejected:
        expected = ('TASK_FOLLOWUP_REFERENCE_REQUIRED' if mode=='ambiguous_catalog'
                    else 'REQUEST_CONTEXT_ADOPTION_MISMATCH|CONTENT_ADOPTION_')
        with pytest.raises(psycopg.Error, match=expected):
            transfer()
    else:
        assert transfer()=='saved'
    with connect(new) as c:
        owner=c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(old['task'],)).fetchone()[0]
        assert str(owner)==(old if rejected else new)['task']
        assert not c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(new['task'],)).fetchone()[0]


@pytest.mark.asyncio
async def test_window_to_media_orders(content_db, monkeypatch):
    """Real ownership transfer and native reservation. No external provider."""
    from types import SimpleNamespace
    from psycopg.types.json import Jsonb
    from services.task_execution import user_changes as inbox, direct_loop
    from services.task_execution.followup import payload, FollowupObservation
    from tests.test_model_directed_dispatch_postgres import initial
    from tests.test_task_execution_operations_postgres import typed_store
    from tests.test_task_execution_user_changes_postgres import steer, capture
    from tests.test_chat_request_updates import _revision_chat, fresh_host
    old,b,state,cp,_=initial(content_db)
    partial=state.model_copy(update={'revision':state.revision+1,'model_rounds_used':2,'status':'partial'})
    with connect(old) as c:
        assert save(c,old,{**cp,'_task_execution':partial.model_dump(mode='json')},expected=0)['outcome']=='saved'
    text='继续原任务，列五项，等我确认'
    _,new,source,_,_=new_turn(content_db,old=old,text=text)
    with psycopg.connect(content_db) as c:
        c.execute("UPDATE messages SET content=%s WHERE id=%s",(Jsonb([dict(type='text',text=text),
            dict(type='image',url='https://invalid/photo.png',workspace_path='images/photo.png')]),new['message']))
    with connect(new) as c:
        source=c.execute('SELECT read_agent_task_followup(%s,%s)',(new['task'],new['token'])).fetchone()[0]['source']
        snap=c.execute('SELECT read_agent_request_context(%s,%s)',(new['task'],new['token'])).fetchone()[0]
        snap["image_reference_version"]=1
        fresh={'messages':[{'role':'user','content':text}], 'next_model_round':2,
               '_request_context_v1':snap,'safe_point':'after_tool'}
        c.execute("SELECT save_generation_checkpoint(%s,%s,'after_tool',%s)",(new['task'],new['token'],Jsonb(fresh)))
        obs=FollowupObservation(relation='continue',evidence=['继续原任务'])
        merged=payload(source,fresh,task_id=new['task'],turn_id=new['turn'],model_round=2,usage={},observation=obs)
        result=adopt(c,new,source,obs.model_dump(mode='json'),merged)
        assert result['outcome']=='saved'
        restored=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
    actor,prepared,handler,request,_=fresh_host(text)
    actor.task_bootstrap=replace(b,task_id=UUID(new['task']),input_message_id=UUID(new['message']))
    actor.task_id,actor.turn_id,actor.conversation_id=new['task'],new['turn'],new['conv']
    actor.checkpoint_base=restored
    actor.task_execution_state=TaskState.model_validate(restored['_task_execution'])
    actor.committed_task_execution_revision=actor.task_execution_state.revision
    actor.task_user_changes=inbox.restore(restored,root_task_id=old['task'],owner_task_id=new['task'])
    direct_loop.restore_plan(actor,restored)
    actor._steer_messages.extend(i.message for i in actor.task_user_changes.items if not i.delivered)
    prepared.messages=copy.deepcopy(restored['messages'])
    prepared.execution_context=replace(prepared.execution_context,actor_user_id=new['user'],
        workspace_owner_id=new['user'],task_id=new['task'],conversation_id=new['conv'])
    handler.db=IdentityDB(new['user'],None)
    request=replace(request,task_id=new['task'],conversation_id=new['conv'],user_id=new['user'],
        context_anchor=SimpleNamespace(input_message_id=new['message'],base_revision=snap['context_revision']))
    row=next(i for i in restored['_request_context_v1']['requests'] if i['message_id']==new['message'])
    assert row['images'] and actor.task_execution_state.root_task_id==UUID(old['task'])

    async def checkpoint(point, body):
        with connect(new) as c:
            return save(c,new,body,expected=body['_task_execution_expected_revision'])
    actor._replay_checkpoint_callback=checkpoint

    def append(message):
        with connect(new) as c:
            event=steer(c,new,message)
            value=capture(c,new,event)
            assert value['outcome']=='captured'
        actor.task_user_changes=inbox.merge(actor.task_user_changes,value['inbox'],root_task_id=old['task'])
        actor._steer_messages.append(message)

    counts=[]
    def confirmed(expected):
        with connect(new) as c:
            saved=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
            counts.append(len(saved['_task_execution']['operations']))
            directive=saved['_media_decisions_v1']['items'][-1]
            assert c.execute('SELECT agent_media_decision_items(%s,%s,%s)',
                (Jsonb(saved['_task_execution']),Jsonb(saved),directive['event_id'])).fetchone()[0]==expected

    resumed=SimpleNamespace(host=(actor,prepared,handler,request,row),store=typed_store(new),
        steer=append,check_confirmation=confirmed)
    await _revision_chat(monkeypatch,True,True,True,'off',resumed=resumed)
    with connect(new) as c:
        owner,current=c.execute('SELECT owner_task_id,state FROM agent_task_states WHERE root_task_id=%s',
            (old['task'],)).fetchone()
        assert str(owner)==new['task']
        assert counts==[0,2]
        print('joint-order-proof',dict(root=old['task'],actor=new['task'],before=counts,
            orders=[(o['id'],o['status']) for o in current['operations']]))
        assert [op['status'] for op in current['operations']]==['completed','accepted','accepted']
        assert len({op['id'] for op in current['operations']}) == 3
        assert c.execute("SELECT count(*) FROM tool_invocations WHERE task_id=%s AND tool_name='generate_image'",
                         (new['task'],)).fetchone()[0] == 3
        assert not c.execute("SELECT count(*) FROM credit_transactions WHERE task_id=%s",
                             (new['task'],)).fetchone()[0]

    # The downgrade changes only the two function bodies. Existing transfers,
    # decisions and operation receipts must still be readable, without a replay.
    root=__import__('pathlib').Path(__file__).parents[1]/'migrations'
    with psycopg.connect(content_db) as db:
        def facts():
            return db.execute("""SELECT s.owner_task_id,s.state,c.state->'_media_decisions_v1',
                c.state->'_task_followup_input_checkpoint',c.state->'_task_user_changes'
                FROM agent_task_states s JOIN conversation_turn_checkpoints c ON c.task_id=s.owner_task_id
                WHERE s.root_task_id=%s""",(old['task'],)).fetchone()
        def installed():
            rows=db.execute("""SELECT pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace='public'::regnamespace
                AND proname IN ('adopt_agent_task_followup','agent_media_decision_items',
                                'read_agent_request_context','guard_agent_task_user_changes')""").fetchall()
            assert len(rows)==4
            return ''.join(row[0] for row in rows)
        assert '_request_resolution_v1' not in installed()
        before=facts()
        assert before[1]==current and len(before[2]['items'])==2 and before[3]['_request_context_v1']==snap
        db.execute((root/'rollback/395_agent_followup_evidence_rollback.sql').read_text())
        assert facts()==before and '_request_resolution_v1' in installed()
        db.execute((root/'395_agent_followup_evidence.sql').read_text())
        assert facts()==before and '_request_resolution_v1' not in installed()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['waiting','file'])
async def test_sql_delivered_media_evidence(content_db,monkeypatch,mode):
    from psycopg.types.json import Jsonb
    from tests.test_chat_request_updates import _explicit_saved_image_offer
    actor=await _explicit_saved_image_offer(monkeypatch,mode)
    original=actor.checkpoint_base
    state=actor.task_execution_state.model_dump(mode='json')
    proof,=original['_media_decisions_v1']['items']
    with psycopg.connect(content_db) as c:
        def read(snapshot):
            return c.execute('SELECT agent_media_decision_items(%s,%s,%s)',
                (Jsonb(state),Jsonb(snapshot),proof['event_id'])).fetchone()[0]
        assert read(original)==[2]
        for variant in ('duplicate','event','attachment','undelivered','unseen','version','item'):
            cp=copy.deepcopy(original)
            ledger=cp['_media_decisions_v1']['items']
            changes=cp['_task_user_changes']['items']
            if variant=='duplicate':
                ledger.append(copy.deepcopy(proof))
            elif variant=='event':
                changes.append(copy.deepcopy(changes[-1]))
            elif variant=='attachment':
                changes[-1]['attachments']=[dict(kind='file',workspace_path='other.xlsx',resource_ref='fref1_changed')]
            elif variant=='unseen':
                cp['_task_direct_seen']=[]
            elif variant=='undelivered':
                changes[-1]['delivered']=False
            elif variant=='version':
                ledger[0]['revision']+=1
            else:
                ledger[0]['approved_items']=[55]
            assert read(cp)==[],variant


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [
    *(f'{prefix}tworoot{wait}{pos}/direct' for prefix in ('','reverse-')
      for wait in (0,1) for pos in ('n','0','1','ambiguous','inspect')),
    'restartpre-tworoot00/direct','restartpost-tworoot11/direct',
    *(f'tworoot{wait}{pos}/{path}' for wait in (0,1) for pos in ('n','0','1')
      for path in ('without_read','read_other')),
    'tworoot1conflict/direct','reverse-tworoot1conflict/direct',
    *(f'staleedit-{kind}/direct' for kind in ('patchs','patchcontrol','patchqs1')),
    *(f'filename{word}-{kind}{order}n/direct' for word in ('status','report')
      for kind in ('combo','narrow') for order in ('gsq','qsg')),
    'joined/direct','joined/before_discover','restartagain/direct','lostref/direct',
    *(f'{kind}{order}{pos}/direct' for kind in ('combo', 'narrow')
      for order in ('gqs','gsq','qgs','qsg','sgq','sqg') for pos in ('n','0','1','3')),
    *(f'patch{order}{pos}/direct' for order in ('sq','qs') for pos in ('n','0','1','2')),
    'patchs/direct', 'patchcontrol/direct',
    'patchsqn/commentary','patchqs1/commentary','patchs/commentary','restartpre-patchs/direct',
    *(f'{step}-{case}/direct' for step in ('restartpre', 'restartpost', 'lostref')
      for case in ('patchsqn', 'patchqs1', 'badarg0', 'badargmiddle', 'narrowqgsn', 'narrowsgq3')),
    *(f'patch{order}{pos}/{point}' for order in ('sq','qs') for pos in ('n','1')
      for point in ('after_save','after_save_stop','after_save_revoked','after_save_hidden')),
    *(f'badarg{mode}/direct' for mode in ('first','last','0','1','2','middle')),
    *(f'{case}/{path}' for case in ('deniedref','restartpre','restartpost')
      for path in ('direct','before','before_discover','before_twice','same','switch')),
    *(f'{case}/resume_only:{point}' for case in ('rejectstart','rejectend','rejectmiddle','restart')
      for point in ('after_tool','rpc','captured')),
    'restartreject/resume_only:captured','rejectstop/resume_interrupt:after_tool',
    'restartstop/resume_only:rpc','restartbad/first_only:after_tool','restart/first_only:after_tool','restart/last_only:after_tool','lost/first_only:after_tool',
    *(f'{order}_only:{point}' for order in ('first', 'last')
      for point in ('after_model','before_tool','after_tool','rpc','captured')),
    'middle_only:after_tool','reordered_only:after_tool','revoked_only:after_tool','updated_only:after_tool',
    'sum_only:after_tool','limited_only:after_tool','altered_only:after_tool','hidden_only:after_tool',
    *(f'{damage}_only:after_tool' for damage in ('absent','duplicate','foreign','contradict','sibling')),
    "direct","before","same","switch","request","resume_request","resume_before","resume_after","resume_before_after","before_pick",
    "before_file","before_twice","before_duplicate","before_discover","before_pending","before_unseen",
    "before_bad_prefix","before_actor","before_same_input","before_replay","before_request_sha","interrupt:rpc","resume_interrupt:rpc","interrupt:captured","resume_interrupt:captured",
    "change:after_model","change:before_tool","change:after_tool","change:rpc","change:captured",
    "resume_change:after_model","resume_change:after_tool","resume_change:rpc","resume_change:captured",
    "interrupt:after_model","interrupt:before_tool","interrupt:after_tool",
    "before_forged","before_phase","before_stale","twice_only:after_tool","only:after_model","only:before_tool","only:after_tool","only:rpc","only:captured",
    "resume_only:after_tool","resume_only:rpc","resume_only:captured","resume_interrupt:after_model","resume_interrupt:after_tool"])
async def test_direct_confirmation_transfer(content_db,monkeypatch,route):
    from unittest.mock import AsyncMock
    # These transfer cases exercise the database checkpoint with a simulated user.
    # The real, single-use approval window is checked in test_image_batch_review.
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', AsyncMock(return_value=True))
    await exercise_transfer(content_db,monkeypatch,route)


async def exercise_transfer(content_db,monkeypatch,route, *, read_chain=None):
    query_tool = read_chain.name if read_chain else 'file_search'
    query_args = getattr(read_chain, 'arguments', dict(query='合同') if query_tool=='web_search' else dict(keyword='合同'))
    siblings = getattr(read_chain,'batch',[(query_tool,query_args)])
    sibling_names = [name for name,_ in siblings]
    extra_text = getattr(read_chain, 'instruction', '同时在工作区查找合同文件')
    from services.conversation_commands import SafePoint, ConversationCommand, CommandType
    from tests.test_task_execution_user_changes_postgres import capture
    from uuid import uuid4
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from psycopg.types.json import Jsonb
    from tests.test_chat_input_facts import fresh_host, install_image_acceptance
    from tests.tool_runtime_support import sampled_attempt
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.handlers.chat import execution_engine as engine
    from services.task_execution import followup, direct_loop, user_changes
    from services.tools import build_legacy_catalog
    from services.tools.model_contracts import offered_argument_error
    import asyncio
    case_id = route
    scenario, _, route = route.rpartition('/')
    interrupt, _, scenario = scenario.rpartition('-')
    interrupt = interrupt or scenario
    cancelled=[]
    refusal = {'restartreject':'rejectmiddle','rejectstop':'rejectend'}.get(scenario,scenario)
    order = route.split('_',1)[0]
    corrupt = order in ('absent','duplicate','foreign','contradict')
    keyword = 'code_execute.'+interrupt[8:]+'.xlsx' if interrupt.startswith('filename') else '合同'
    stale = interrupt=='staleedit'
    multi = scenario.startswith('tworoot')
    ambiguous = multi and scenario.endswith('ambiguous')
    conflict = multi and scenario.endswith('conflict')
    inspect = multi and scenario.endswith('inspect')
    reverse = multi and (interrupt=='reverse' or getattr(read_chain,'reverse',False))
    other_waits = multi and scenario[7]=='1'
    narrow = scenario.startswith('narrow')
    if narrow:
        scenario = 'combo' + scenario[len('narrow'):]
    revision = scenario.startswith('patch')
    malformed = scenario.startswith('badarg')
    joined = revision or malformed or scenario=='joined' or scenario.startswith('combo')
    direct_case = joined or scenario in ('deniedref','restartpre','restartpost','restartagain','lostref')
    mixed = (not multi and bool(scenario) and not direct_case) or corrupt or order in ('first','last','middle','reordered','sibling','revoked','updated','sum','limited','altered','hidden')
    draft = dict(title='方案',items=[dict(title=f'稿件{i}',blocks=[dict(text=f'原版完整内容{i}。',purpose='input')])
                                     for i in range(1,6)]) if revision else None
    if read_chain and not revision:
        draft=dict(title='湖景',items=[dict(title=f'场景{i}',body=f'山间的湖面，远山倒影，构图{i}。') for i in range(1,4)])
    lookup = (scenario not in ('patchs','patchcontrol') and (not malformed or scenario=='badargmiddle'))
    old,new,source,doc,prior,_,_,_,text=await _saved_turn(content_db,waiting=other_waits if reverse else not (revision or inspect), draft=draft,
        request_text='另存独立稿件' if multi else (
            '只改第三项背景为湖景' + ('，'+extra_text if lookup else '')) if revision else None,
        extra=('，同时在工作区查找合同文件并计算10+20+30' if scenario.startswith('combo') else '，同时在工作区查找合同文件' if joined else ''))
    if multi:
        second,new,latest,other_doc,*_=await _saved_turn(content_db,current=new,draft=draft,
            waiting=not inspect if reverse else other_waits,
            request_text='查看第二项' if inspect else '继续原任务，确认生成第二项')
        with connect(new) as c:
            history=c.execute('SELECT read_agent_task_followup(%s,%s)',(new['task'],new['token'])).fetchone()[0]
            source=c.execute('SELECT read_agent_content_followup(%s,%s,%s)',(new['task'],new['token'],old['task'])).fetchone()[0]['source']
        assert latest['state']['root_task_id']==second['task']
        assert doc['artifact_id'] != co.catalog(TaskState.model_validate(latest['state']))[0]['artifact_id']
        if reverse:
            old,second,doc,other_doc,source=second,old,other_doc,doc,latest
        text=source['message']
    r,p,h,q,_=fresh_host(text)
    r.task_id,r.turn_id,r.conversation_id=new['task'],new['turn'],new['conv']
    r.task_bootstrap=replace(prior.task_bootstrap,task_id=UUID(new['task']),input_message_id=UUID(new['message']))
    with connect(new) as c:
        snap=c.execute('SELECT read_agent_request_context(%s,%s)',(new['task'],new['token'])).fetchone()[0]
    snap['image_reference_version']=1
    r.checkpoint_base={'_request_context_v1':snap}
    r.task_followup_candidate=source
    if multi:
        r.task_followup_candidate=history['source']
        r.task_content_groups=history['other_groups']
        async def read_root(root):
            with connect(new) as c:
                return c.execute('SELECT read_agent_content_followup(%s,%s,%s)',(new['task'],new['token'],root)).fetchone()[0]['source']
        r.read_content_root=read_root
    p.execution_context=replace(p.execution_context,actor_user_id=new['user'],workspace_owner_id=new['user'],
        conversation_id=new['conv'],task_id=new['task'],
        feature_flags={**p.execution_context.feature_flags,'chat_image_async_enabled':True})
    h.db=IdentityDB(new['user'],None)
    q=replace(q,user_id=new['user'],conversation_id=new['conv'],task_id=new['task'],
        context_anchor=SimpleNamespace(input_message_id=new['message'],base_revision=snap['context_revision']))
    p.stream_kwargs={}
    p.core_tools.append(build_legacy_catalog().require('generate_image').to_schema())
    from services.tools.resource_access import resource_boundary
    p.execution_context = replace(p.execution_context, resource_access=resource_boundary(h).as_dict())
    if order in ('sum','limited') or scenario.startswith('combo') or 'code_execute' in sibling_names:
        p.execution_context=replace(p.execution_context,permission_mode='auto',
            feature_flags={**p.execution_context.feature_flags,'sandbox_enabled':True,'file_workspace_enabled':True})
        p.core_tools.append(build_legacy_catalog().require('code_execute').to_schema())
    if joined:
        async def premature(calls,*args,**kwargs):
            pytest.fail('dispatch before adoption: '+str([c['name'] for c in calls]))
        h._execute_tool_calls.side_effect=premature
    if query_tool == 'knowledge_discover':
        p.execution_context = replace(p.execution_context,
            feature_flags={**p.execution_context.feature_flags, 'knowledge_auto_discovery':True})
    if mixed or joined:
        if not any(t['function']['name']==query_tool for t in p.core_tools):
            p.core_tools.append(build_legacy_catalog().require(query_tool).to_schema())
    monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))

    async def checkpoint(point,body):
        with connect(new) as c:
            return c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',
                (new['task'],new['token'],point.value,Jsonb({**body,'safe_point':point.value}))).fetchone()[0]
    def receipts(messages):
        return [m for m in messages if m.get('role')=='tool']

    transfers=[]
    async def transfer(candidate,observation,merged):
        if corrupt or route in ('before_bad_prefix','before_request_sha','before_same_input','before_actor','before_forged','before_phase','before_stale'):
            raw=copy.deepcopy(merged['_task_followup_input_checkpoint'])
            if corrupt:
                messages = raw['messages']
                active, = [m for m in receipts(messages) if json.loads(m['content'])['ok']]
                if order == 'absent':
                    messages.remove(active)
                elif order == 'foreign':
                    active['tool_call_id']='not-a-real-call'
                else:
                    other=copy.deepcopy(active)
                    if order=='contradict':
                        other['content']=json.dumps(dict(status='not_executed',ok=False))
                    messages.append(other)
            elif route in ('before_forged','before_phase'):
                raw['_content_response_v1']['phase']='superseded' if route=='before_forged' else 'unknown'
            elif route=='before_stale':
                from services.task_execution.reducer import digest
                raw['_content_response_v1']['input_revision']=digest([new['task'],new['message'],str(snap['context_revision'] or ''),[]])
            elif route=='before_bad_prefix':
                raw['_content_response_v1']['calls_sha256']='0'*64
            elif route=='before_request_sha':
                raw['_request_context_v1']['requests'][0]['source_sha256']='0'*64
            elif route=='before_actor':
                raw['_content_response_v1']['owner_task_id']=old['task']
            else:
                raw['_content_response_v1']['handoff_root_task_id']=new['task']
            await checkpoint(SafePoint.AFTER_TOOL,raw)
            merged=followup.payload(candidate,raw,task_id=new['task'],turn_id=new['turn'],
                model_round=1,usage={},observation=followup.FollowupObservation.model_validate(observation))
        h._execute_tool_calls.assert_not_awaited()
        if ((interrupt=='restartpost' or interrupt.startswith('restart') and stopped) and not cancelled
                or scenario=='restartagain' and len(cancelled)<2):
            cancelled.append(True)
            raise asyncio.CancelledError
        if when in ('rpc','captured') and not events:
            from tests.test_task_execution_user_changes_postgres import steer
            with connect(new) as c:
                event=steer(c,new,notice)
                events.append(event)
                if when=='captured':
                    capture(c,new,event)
        with connect(new) as c:
            result=adopt(c,new,candidate,observation,merged)
            transfers.append(result['outcome'])
            if route=='before_replay':
                assert adopt(c,new,candidate,observation,merged)['payload']==result['payload']
        if interrupt in ('lost','lostref') and result['outcome']=='saved':
            cancelled.append(True)
            raise asyncio.CancelledError
        return result
    r._replay_checkpoint_callback=checkpoint
    r.task_followup_adopt=transfer
    when=route.partition(':')[2]
    change='change:' in route
    notice='改成只生成第一项' if change else '我的要求变了，先停下，保持等待！'
    twice=route.startswith('twice_only:')
    only='only:' in route
    if only:
        notice='先接回原任务，别生成图片'
    stopped=[]
    emitted=[]
    events=[]
    original=r.safe_point
    async def record(event):
        with connect(new) as c:
            box=capture(c,new,event)['inbox']
            if route=='before_duplicate':
                assert capture(c,new,event)['inbox']==box
            return box
    r.task_user_change_capture=record
    async def inject(at, **kw):
        before=not when and 'before' in route and route!='before_file' and at==SafePoint.BEFORE_MODEL
        after=route in ('same','switch','before_file') and at==SafePoint.AFTER_TOOL and 'read_conversation_text' in emitted
        restored = (route.endswith('_after') and r.task_execution_state is not None
                    and at==SafePoint.BEFORE_MODEL and len(events)==int('before' in route))
        restored = restored or (order=='updated' and r.task_execution_state is not None
                                and at==SafePoint.BEFORE_MODEL and len(events)==1)
        if stale and not events and co.SAVE in emitted and at==SafePoint.AFTER_TOOL:
            after=True
        second = twice and len(events)==1 and len(emitted)==2 and at.value==when
        if (not events and (before or after or (when==at.value and emitted and r.task_execution_state is None))) or restored or second:
            message=notice if when else '我改主意了，请接回并生成第二项'
            if stale: message='先把原任务接回来，暂时不要修改'
            if restored and order=='updated':
                message='先不要查询文件了'
            if twice and not second:
                message='改成只生成第一项'
            payload={'message':message}
            if route=='before_file':
                from services.task_execution import steer_attachments
                payload['attachments']=[dict(kind='file',workspace_path='uploads/x.csv',resource_ref='fref1_fixture')]
                monkeypatch.setattr(steer_attachments,'project',lambda *a,**kw: ('已核附件',[]))
            for index in range(2 if route in ('before_twice','before_duplicate') else 1):
                with connect(new) as c:
                    event=events[0] if index and route=='before_duplicate' else c.execute(
                        'SELECT append_conversation_steer(%s,%s,%s,%s,%s)',
                        (new['conv'],new['task'],new['turn'],str(uuid4()),Jsonb(payload))).fetchone()[0]['event_id']
                events.append(event)
                r.push(ConversationCommand(str(event),CommandType.STEER,new['conv'],new['task'],
                    event_id=str(event),payload=payload))
        if order=='altered' and emitted and emitted[-1]=='resume_task_execution' and at==SafePoint.AFTER_TOOL:
            for m in kw['replay_payload']['messages']:
                for c in m.get('tool_calls') or []:
                    if c['function']['name']=='file_search':
                        c['function']['arguments']='{"keyword":"其他"}'
        if order=='sibling' and emitted and emitted[-1]=='resume_task_execution' and at==SafePoint.AFTER_TOOL:
            sibling, = [m for m in receipts(kw['replay_payload']['messages']) if json.loads(m['content']).get('status')=='pending_handoff']
            sibling['content']=json.dumps(dict(status='resuming',ok=True))
        if order=='reordered' and r.task_execution_state is None and emitted and emitted[-1]=='resume_task_execution' and at==SafePoint.AFTER_TOOL:
            messages=kw['replay_payload']['messages']
            replies=[i for i,m in enumerate(messages) if m.get('role')=='tool'
                     and json.loads(m['content']).get('status') in ('pending_handoff','resuming')]
            assert len(replies)>=2
            messages[replies[0]],messages[replies[-1]]=messages[replies[-1]],messages[replies[0]]
            messages.insert(replies[1],dict(role='system',content='本轮工作区事实未变化。'))
        result=await original(at,**kw)
        if interrupt in ('restartprecheck','restartrefused'):
            with connect(new) as db:
                row=db.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()
            stored=receipts(row[0].get('messages',[])) if row else []
            refusal=any('TASK_FOLLOWUP_REFERENCE_REQUIRED' in str(m) or '确认须对应同一版本' in str(m) for m in stored)
            if ((interrupt=='restartprecheck' and at==SafePoint.BEFORE_MODEL and
                    emitted==['read_conversation_text'] and len(stored)==1)
                    or (interrupt=='restartrefused' and refusal)):
                print('NO TRANSFER CUT', interrupt, at, len(stored), refusal)
                raise asyncio.CancelledError
        if (interrupt=='restartpre' and not cancelled and at==SafePoint.BEFORE_TOOL
                and (r.checkpoint_base.get('_content_response_v1',{}).get('handoff_root_task_id')
                     or revision and co.SAVE in emitted)):
            cancelled.append(True)
            raise asyncio.CancelledError
        return result
    monkeypatch.setattr(r,'safe_point',inject)
    async def model(**kwargs):
        attempt=sampled_attempt(kwargs['tools'],kwargs.get('tool_choice'))
        tools={t['function']['name']:t['function']['parameters'] for t in kwargs['tools']}
        if route.endswith('_after') and r.task_execution_state is not None and 'generate_image' not in emitted:
            assert len(events)==1+int('before' in route)
            assert '我改主意了，请接回并生成第二项' in str(kwargs['messages'])
        assert 'resolve_request_target' not in str(kwargs.get('messages'))
        assert 'resolve_request_target' not in tools and '_request_resolution_v1' not in r.checkpoint_base
        if direct_case and cancelled and r.task_execution_state is None:
            pytest.fail('unexpected model resampling before adoption')
        if scenario=='restartstop' and cancelled:
            assert str(kwargs['messages']).count('不要接回，先停下')==1
            yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='已停下。')
            return
        if mixed and r.task_execution_state is not None and order not in ('revoked','updated','hidden'):
            assert searches, '同批有效调用必须在再次采样前接续'
        if when and notice in str(kwargs['messages']) and not stopped:
            if refusal.startswith('reject'):
                from services.task_execution.pending_batch import pending_calls
                assert pending_calls(p.messages)[0]==()
                closed=[json.loads(m['content']) for m in receipts(p.messages)]
                assert len(closed)==3 and sum(x.get('status')=='superseded' for x in closed)==2
                assert not any(x.get('ok') for x in closed)
            assert str(kwargs['messages']).count(notice)==1
            stopped.append(True)
            if not change and not only:
                yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='保持等待。')
                return
        elif ambiguous and 'resume_task_execution' in emitted:
            yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='需要明确任务。')
            return
        elif twice and len(emitted)==1:
            assert str(kwargs['messages']).count('改成只生成第一项')==1
        elif not (stale and events and not transfers) and ('generate_image' in emitted or co.SAVE in emitted) and not (cancelled and r.task_execution_state is None):
            yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='结束')
            return
        name='generate_image'
        if multi:
            from services.task_execution.image_reference_catalog import for_runtime
            ref=for_runtime(r).contents.reverse[doc['artifact_id']]
            name='read_conversation_text' if not emitted and route!='without_read' else 'generate_image'
            if route=='read_other' and not emitted:
                ref=for_runtime(r).contents.reverse[other_doc['artifact_id']]
            args=dict(content_source=dict(content_ref=ref,item_index=2,revision=1))
            if emitted:
                assert json.loads(receipts(p.messages)[0]['content'])['ok']
            if emitted and inspect:
                assert ('confirmation_proposal' in tools[name]['properties']) == other_waits
                yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='仅查看。')
                return
            if emitted and ambiguous:
                name,args='resume_task_execution',dict(relation='continue')
            elif name=='generate_image':
                args.update(confirmation_proposal=tools[name]['properties']['confirmation_proposal']['enum'][0])
        elif stale and events:
            assert 'CONTENT_READ_REQUIRED' in str(p.messages)
            name,args='resume_task_execution',dict(relation='continue')
        elif revision:
            ref=tools['read_conversation_text']['properties']['content_source']['properties']['content_ref']['enum'][0]
            if not emitted:
                name='read_conversation_text'
                args=dict(content_source=dict(content_ref=ref, revision=1, item_index=2 if stale else 3))
            else:
                name=co.SAVE
                original=co.load(TaskState.model_validate(source['state']),dict(artifact_id=doc['artifact_id'],item_index=3))[2]
                args=dict(base=dict(content_ref=ref,revision=1,item_index=3),
                    updates=[dict(item_index=3,block_ops=[dict(op='replace',block_id=original.blocks[0].id,
                        text='新版湖景。',purpose='input')])])
        elif only and stopped:
            if r.task_execution_state is not None:
                yield StreamChunk(attempt_context=attempt,finish_reason='stop',content='已接回。')
                return
            name,args='resume_task_execution',dict(relation='amend')
        elif not emitted and route=='before_discover':
            name,args='find_available_tools',dict(query=name)
        elif not emitted and route in ('same','switch','request','resume_request','before_pick','before_file'):
            name='read_conversation_text'
            props=tools[name]['properties']
            ref=props['content_source']['properties']['content_ref']['enum'][0]
            args=dict(content_source=dict(content_ref=ref,revision=1,item_index=2 if route=='same' else 3))
        elif route.startswith('resume') and r.task_execution_state is None and 'resume_task_execution' not in emitted:
            name,args='resume_task_execution',dict(relation='amend')
        elif name not in tools:
            assert not emitted
            name,args='find_available_tools',dict(query=name)
        else:
            props=tools[name]['properties']
            ref=props['content_source']['properties']['content_ref']['enum'][0]
            args=dict(content_source=dict(content_ref=ref,item_index=1 if stopped or (twice and emitted) else 2,revision=doc['revision']),
                confirmation_proposal=props['confirmation_proposal']['enum'][0])
        assert not offered_argument_error(name,args,tools[name])
        emitted.append(name)
        batch=[(str(len(emitted)), name, args)]
        if conflict and name=='generate_image':
            other=copy.deepcopy(args)
            other['content_source']['content_ref']=for_runtime(r).contents.reverse[other_doc['artifact_id']]
            batch.append(('different-root',name,other))
        if multi and name=='generate_image' and scenario[-1].isdigit():
            batch.insert(int(scenario[-1]),('resume','resume_task_execution',dict(relation='continue')))
        if mixed and name=='resume_task_execution':
            batch.insert(0 if order!='first' else 1, (f'search-{len(emitted)}','file_search',{'keyword':'合同'}))
            if order in ('sum','limited'):
                batch.append(('sum','code_execute',dict(code='print(10+20+30)',description='计算总和')))
            if order in ('middle','reordered'):
                batch.append(('search-b','file_search',{'keyword':'清单'}))
        if name==co.SAVE and revision:
            if lookup:
                for idx,(other_name,other_args) in enumerate(siblings):
                    batch.insert(int(scenario[5]=='s')+idx,('lookup' if idx==0 else f'lookup-{idx}',other_name,other_args))
            if scenario=='patchcontrol' or scenario[-1].isdigit():
                batch.insert(1 if scenario=='patchcontrol' else int(scenario[-1]),
                             ('resume','resume_task_execution',dict(relation='amend')))
        if joined and name=='generate_image' and lookup:
            batch.insert(1 if route=='direct' else 0, ('lookup','file_search',dict(keyword='合同')))
        if keyword!='合同' and name=='generate_image': batch[1][2]['keyword']=keyword
        if scenario.startswith('combo') and name=='generate_image':
            parts={'g':batch[0],'q':batch[1],'s':('sum','code_execute',dict(code='print(10+20+30)',description='计算总和'))}
            batch=[parts[k] for k in scenario[5:8]]
            if scenario[-1]!='n':
                batch.insert(int(scenario[-1]),('resume','resume_task_execution',dict(relation='continue')))
        if scenario=='retain' and stopped and name=='resume_task_execution':
            tokens=tools['revise_pending_call']['properties']['proposal']['enum']
            assert len(tokens)==len(batch)
            batch=[(key,'revise_pending_call',dict(proposal=token,action='keep'))
                   for token,(key,_,_) in zip(tokens,batch)]
        for _, tool, raw in batch:
            assert not offered_argument_error(tool,raw,tools[tool])
        if read_chain:
            from services.task_execution.reducer import digest
            print('ISSUED',[(tool,digest(tools[tool]),digest(raw)) for _,tool,raw in batch])
        if malformed and name=='generate_image':
            wrong=dict(query='合同')
            assert offered_argument_error('file_search',wrong,tools['file_search'])
            batch.insert(0 if scenario=='badargfirst' else 1,('bad','file_search',wrong))
            if scenario[-1].isdigit():
                batch.insert(int(scenario[-1]),('resume','resume_task_execution',dict(relation='continue')))
        if scenario=='deniedref' and name=='generate_image':
            assert 'code_execute' not in tools
            batch.insert(0 if route in ('before','before_twice','switch') else 1,
                ('denied','code_execute',dict(code='print(1+1)',description='计算')))
        if refusal.startswith('reject') and not stopped:
            assert 'code_execute' not in tools
            if refusal=='rejectstart':
                batch.reverse()
            batch.insert({'rejectstart':0,'rejectmiddle':1,'rejectend':2}[refusal],
                ('unavailable','code_execute',dict(code='print(1+1)',description='计算')))
        if route=='commentary' and name==co.SAVE:
            yield StreamChunk(attempt_context=attempt,content='我会保留其他四项。')
        yield StreamChunk(attempt_context=attempt,finish_reason='tool_calls',tool_calls=[
            ToolCallDelta(index=i,id=key,name=tool,arguments_delta=json.dumps(raw))
            for i,(key,tool,raw) in enumerate(batch)])
    p.adapter.stream_chat=model
    if route in ('before_pending','before_unseen'):
        from services.task_execution.contracts import TaskError
        await inject(SafePoint.BEFORE_MODEL,replay_payload=engine._build_replay_context(p.messages,[],0))
        with connect(new) as c:
            raw=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
        if route=='before_unseen':
            await engine._inject_runtime_steers(r,p)
            raw['_task_user_changes']=r.task_user_changes.model_dump(mode='json')
            assert raw['_task_user_changes']['items'][0]['delivered'] and not r.task_direct_seen
            await checkpoint(SafePoint.AFTER_TOOL,raw)
        observation=followup.FollowupObservation(relation='amend',evidence=[source['message']])
        with pytest.raises(TaskError,match='TASK_DIRECT_INPUT_CURSOR_INVALID'):
            followup.payload(source,raw,task_id=new['task'],turn_id=new['turn'],model_round=1,usage={},observation=observation)
        h._execute_tool_calls.assert_not_awaited()
        return
    if order in ('sibling','altered'):
        from services.task_execution.contracts import TaskError
        with pytest.raises(TaskError, match='TASK_FOLLOWUP_RECEIPT_INVALID'):
            await engine.execute_chat(handler=h,request=q,runtime=r)
        assert not transfers
        h._execute_tool_calls.assert_not_awaited()
        return
    if corrupt or route in ('before_bad_prefix','before_request_sha','before_same_input','before_actor','before_forged','before_phase','before_stale'):
        with pytest.raises(psycopg.Error,match='REQUEST_CONTEXT_ADOPTION_MISMATCH|CONTENT_ADOPTION_PROPOSAL_INVALID'):
            await engine.execute_chat(handler=h,request=q,runtime=r)
        h._execute_tool_calls.assert_not_awaited()
        with connect(new) as c:
            assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',
                (old['task'],)).fetchone()[0])==old['task']
        return
    def check_no_dispatch():
        with connect(new) as db:
            counts=[db.execute(f'SELECT count(*) FROM {table} WHERE task_id=%s',(new['task'],)).fetchone()[0]
                    for table in ('tool_invocations','credit_transactions')]
            assert counts==[0,0]
            print('NO_DISPATCH',new['task'],old['task'],db.execute('select current_user').fetchone()[0],
                  counts,transfers,len(events),len(receipts(p.messages)))
    if when and not change and not only:
        await engine.execute_chat(handler=h,request=q,runtime=r)
        assert stopped==[True] and len(events)==1
        if read_chain: check_no_dispatch()
        h._execute_tool_calls.assert_not_awaited()
        with connect(new) as c:
            assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',
                (old['task'],)).fetchone()[0])==old['task']
        return
    replay=q
    restarts = 2 if scenario=='restartagain' else int(interrupt.startswith('restart') or interrupt in ('lost','lostref'))
    for _restart in range(restarts):
        with pytest.raises(asyncio.CancelledError):
            await engine.execute_chat(handler=h,request=replay,runtime=r)
        h._execute_tool_calls.assert_not_awaited()
        with connect(new) as c:
            raw=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
            owner=c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(old['task'],)).fetchone()[0]
            assert str(owner)==(old if interrupt.startswith('restart') else new)['task']
            if interrupt.startswith('restart'):
                source=c.execute('SELECT read_agent_task_followup(%s,%s)',(new['task'],new['token'])).fetchone()[0]['source']
            if scenario=='restartstop':
                from tests.test_task_execution_user_changes_postgres import steer
                event=steer(c,new,'不要接回，先停下')
                capture(c,new,event)
                raw=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
        fresh,prepared,handler,_,_=fresh_host(text)
        fresh.task_id,fresh.turn_id,fresh.conversation_id=r.task_id,r.turn_id,r.conversation_id
        fresh.task_bootstrap=r.task_bootstrap
        fresh.checkpoint_base=raw
        fresh.task_followup_candidate=source if interrupt.startswith('restart') else None
        if multi:
            fresh.task_content_groups=history['other_groups']
            fresh.read_content_root=read_root
        fresh.task_followup_adopt=transfer
        fresh._replay_checkpoint_callback=checkpoint
        fresh.task_user_changes=user_changes.restore(raw,root_task_id=new['task'] if interrupt.startswith('restart') else old['task'],owner_task_id=new['task'])
        if interrupt.startswith('restart') and fresh.task_user_changes:
            fresh._steer_messages.extend(i.message for i in fresh.task_user_changes.items if not i.delivered)
        direct_loop.restore_plan(fresh,raw)
        prepared.messages=copy.deepcopy(raw['messages'])
        prepared.core_tools,prepared.execution_context,prepared.stream_kwargs=p.core_tools,p.execution_context,{}
        prepared.adapter.stream_chat=model
        handler.db=h.db
        r,p,h=fresh,prepared,handler
        monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))
        replay=replace(q,replay_context=raw)
    if scenario in ('restartstop','restartbad'):
        if scenario=='restartbad':
            from services.task_execution.contracts import TaskError
            raw['_task_resume_attempt']['calls_sha256']='0'*64
            with pytest.raises(TaskError, match='TASK_FOLLOWUP_RECEIPT_INVALID'):
                await engine.execute_chat(handler=h,request=replay,runtime=r)
        else:
            await engine.execute_chat(handler=h,request=replay,runtime=r)
            assert '不要接回，先停下' in str(p.messages)
        assert 'saved' not in transfers
        h._execute_tool_calls.assert_not_awaited()
        return
    if ambiguous or inspect or conflict:
        await engine.execute_chat(handler=h,request=replay,runtime=r)
        if conflict:
            replies = receipts(p.messages)[-2:]
            assert len({m['tool_call_id'] for m in replies}) == 2
            assert all('确认须对应同一版本' in str(m['content']) for m in replies)
            assert not r.checkpoint_base.get('_media_decisions_v1',{}).get('items')
        if ambiguous:
            assert history['source']['multiple_roots']
            assert 'TASK_FOLLOWUP_REFERENCE_REQUIRED' in str(receipts(p.messages))
        assert not transfers
        if read_chain:
            if interrupt in ('restartprecheck','restartrefused'):
                assert len(receipts(p.messages))==(2 if ambiguous else 3)
                assert len({m['tool_call_id'] for m in receipts(p.messages)})==len(receipts(p.messages))
            check_no_dispatch()
        with connect(new) as c:
            for root in (old['task'],second['task']):
                assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(root,)).fetchone()[0])==root
        h._execute_tool_calls.assert_not_awaited()
        return
    if interrupt not in ('lost','lostref'):
        with pytest.raises(followup.FollowupRestart):
            await engine.execute_chat(handler=h,request=replay,runtime=r)
    h._execute_tool_calls.assert_not_awaited()
    with connect(new) as c:
        saved=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
        assert not c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(new['task'],)).fetchone()[0]
    if multi:
        with connect(new) as c:
            for root,owner in ((old['task'],new['task']),(second['task'],second['task'])):
                assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(root,)).fetchone()[0])==owner
    if stale:
        assert transfers==['saved'] and len(events)==1
        initial=saved['_task_followup_input_checkpoint']
        assert initial['_task_resume_attempt']['references']=={}
        assert initial['_content_response_v1']['phase']=='rejected'
        assert initial['_content_response_v1']['error_code']=='CONTENT_READ_REQUIRED'
        state=TaskState.model_validate(saved['_task_execution'])
        assert co.catalog(state)[0]['revision']==1 and not state.operations
        return
    if getattr(read_chain,'cut_transfer',False):
        fresh,prepared,handler,_,_=fresh_host(text)
        fresh.task_id,fresh.turn_id,fresh.conversation_id=r.task_id,r.turn_id,r.conversation_id
        fresh.task_bootstrap=r.task_bootstrap
        prepared.core_tools,prepared.execution_context,prepared.stream_kwargs=p.core_tools,p.execution_context,{}
        prepared.adapter.stream_chat=model
        r,p,h=fresh,prepared,handler
        monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))
        print('CUT transfer committed before dispatch')
    if 'before' in route or route in ('same','switch'):
        assert events and set(map(str,events))==set(saved['_task_direct_seen'])
        assert [x['event_id'] for x in saved['_task_user_changes']['items'][:-1]]==list(dict.fromkeys(map(str,events)))
    r.task_execution_state=TaskState.model_validate(saved['_task_execution'])
    assert not r.task_execution_state.operations and r.task_execution_state.root_task_id==UUID(old['task'])
    r.checkpoint_base=saved
    r.task_followup_candidate=None
    r.task_user_changes=user_changes.restore(saved,root_task_id=old['task'],owner_task_id=new['task'])
    r._steer_messages.extend(i.message for i in r.task_user_changes.items if not i.delivered)
    direct_loop.restore_plan(r,saved)
    p.messages=copy.deepcopy(saved['messages'])
    if read_chain and getattr(read_chain,"attach",None):
        h.db,h._actor_runtime = read_chain.db(new),r
        await read_chain.attach(r,new)
    else:
        install_image_acceptance(monkeypatch,r,h)
    if order=='limited' or narrow:
        from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
        p.execution_context=replace(p.execution_context,resource_access=ResourceAccessBoundary(
            (ResourceRule(('read',),paths=('one.xlsx',)), ResourceRule(('list',), directories=('.',))),'selection',True).as_dict())
    if order=='hidden':
        p.core_tools=[tool for tool in p.core_tools if tool['function']['name']!='file_search']
    if order=='revoked':
        p.execution_context=replace(p.execution_context,authorized_tool_names=frozenset())
    if joined:
        accept=h._execute_tool_calls.side_effect
        async def dispatch(batch,*args,**kwargs):
            results=[]
            for c in batch:
                if c['name']=='generate_image':
                    results.extend(await accept([c]))
                else:
                    if c['name']=='code_execute':
                        assert json.loads(c['arguments'])['code']=='print(10+20+30)'
                    else:
                        assert c['name']=='file_search' and json.loads(c['arguments'])=={'keyword':keyword}
                    results.append((c,'查询完成',False,'查询完成'))
            return results
        if read_chain:
            async def dispatch(batch,*args,**kwargs):
                return await read_chain.execute(r,new,batch,*args,**kwargs)
        h._execute_tool_calls.side_effect=dispatch
    searches=[]
    if mixed:
        async def search(batch, *positional, **kwargs):
            assert transfers.count('saved') == 1
            for c in batch:
                args=json.loads(c['arguments'])
                if c['name']=='code_execute':
                    assert args['code']=='print(10+20+30)'
                    searches.append('计算')
                else:
                    assert c['name']=='file_search'
                    searches.append(args['keyword'])
            if read_chain:
                return await read_chain.execute(r,new,batch,*positional,**kwargs)
            return [(c,'查询完成',False,'查询完成') for c in batch]
        h._execute_tool_calls.side_effect=search
    if read_chain and multi:
        async def run_root(calls,*args,**kw):
            return await read_chain.execute(r,new,calls,*args,**kw)
        h._execute_tool_calls.side_effect=run_root
    if read_chain or route.startswith('after_save'):
        def persist(point,body):
            with connect(new) as c:
                return c.execute('SELECT save_agent_task_checkpoint(%s,%s,%s,%s,%s)',
                    (new['task'],new['token'],point.value,Jsonb(body),body['_task_execution_expected_revision'])).fetchone()[0]
        r.committed_task_execution_revision=r.task_execution_state.revision
    if route.startswith('after_save'):
        from services.task_execution.pending_batch import pending_calls
        r.committed_task_execution_revision=r.task_execution_state.revision
        async def after_save(point, body):
            result=persist(point,body)
            if point==SafePoint.AFTER_TOOL and any(c['name']==query_tool for c in pending_calls(body['messages'])[0]):
                assert result['outcome']=='saved'
                raise asyncio.CancelledError
            return result
        r._replay_checkpoint_callback=after_save
        with pytest.raises(asyncio.CancelledError):
            await engine.execute_chat(handler=h,request=replace(q,replay_context=saved),runtime=r)
        h._execute_tool_calls.assert_not_awaited()
        with connect(new) as c:
            if route=='after_save_stop':
                from tests.test_task_execution_user_changes_postgres import steer
                capture(c,new,steer(c,new,'不要再查合同了'))
            saved=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(new['task'],)).fetchone()[0]
        assert [c['name'] for c in pending_calls(saved['messages'])[0]]==sibling_names
        if route == 'after_save_no_proof':
            del saved['_chat_content_tools']['proposal_digests']
        if route == 'after_save_tamper':
            pending_query, = pending_calls(saved['messages'])[0]
            fn, = [tc['function'] for m in saved['messages'] for tc in m.get('tool_calls', ())
                   if tc['id'] == pending_query['id']]
            fn['arguments'] = json.dumps({key: '另一份' for key in query_args})
        interrupt_read = route in ('after_save_replay', 'after_save_reserved', 'after_save_entered')
        for attempt in range(2 if interrupt_read else 1):
            fresh,prepared,handler,_,_=fresh_host(text)
            fresh.task_id,fresh.turn_id,fresh.conversation_id=r.task_id,r.turn_id,r.conversation_id
            fresh.task_bootstrap=r.task_bootstrap
            fresh.task_execution_state=TaskState.model_validate(saved['_task_execution'])
            fresh.committed_task_execution_revision=fresh.task_execution_state.revision
            assert [v['revision'] for v in co.catalog(fresh.task_execution_state)]==[2]
            fresh.checkpoint_base=saved
            fresh.task_user_changes=user_changes.restore(saved,root_task_id=old['task'],owner_task_id=new['task'])
            fresh._steer_messages.extend(i.message for i in fresh.task_user_changes.items if not i.delivered)
            direct_loop.restore_plan(fresh,saved)
            prepared.messages=copy.deepcopy(saved['messages'])
            prepared.core_tools,prepared.execution_context,prepared.stream_kwargs=p.core_tools,p.execution_context,{}
            prepared.adapter.stream_chat=model
            handler.db=h.db
            if read_chain and getattr(read_chain,"attach",None):
                handler._actor_runtime = fresh
                await read_chain.attach(fresh,new)
            if route=='after_save_hidden':
                if query_tool=='knowledge_discover':
                    prepared.execution_context=replace(prepared.execution_context,
                        feature_flags={**prepared.execution_context.feature_flags,'knowledge_auto_discovery':False})
                prepared.core_tools=[t for t in prepared.core_tools if t['function']['name']!=query_tool]
            if route=='after_save_revoked':
                prepared.execution_context=replace(prepared.execution_context, authorized_tool_names=frozenset())
            handler._execute_tool_calls.side_effect=dispatch
            r,p,h=fresh,prepared,handler
            monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))
            if interrupt_read and attempt == 0:
                r._replay_checkpoint_callback = AsyncMock(side_effect=persist)
                with pytest.raises(asyncio.CancelledError):
                    await engine.execute_chat(handler=h, request=replace(q, replay_context=saved), runtime=r)
                with connect(new) as c:
                    saved = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',
                                      (new['task'],)).fetchone()[0]
                assert [c['name'] for c in pending_calls(saved['messages'])[0]] == [query_tool]
    r._replay_checkpoint_callback=AsyncMock(side_effect=persist) if read_chain else AsyncMock(return_value={'outcome':'saved'})
    await engine.execute_chat(handler=h,request=replace(q,replay_context=saved),runtime=r)
    if only:
        if scenario in ('restart','restartreject'):
            assert emitted==(['resume_task_execution'] if route.startswith('resume') else ['generate_image'])+['resume_task_execution']
        if mixed:
            expected=['合同','清单'] if order in ('middle','reordered') else ['合同']
            if order=='sum':
                expected.append('计算')
            if order=='limited':
                from services.tools.catalog import build_capability_catalog
                from services.tools.policy import ToolPolicy
                decision=ToolPolicy(build_capability_catalog()).decide('file_search',p.execution_context,dict(keyword='合同'))
                assert decision.outcome=='allow'
            if order=='hidden':
                assert 'tool_unavailable_after_handoff' in str(p.messages)
            assert searches==([] if order in ('revoked','updated','hidden') else expected)
            assert not direct_loop.restored_content_calls(r, {'file_search'}, q)
            if order=='updated':
                assert '先不要查询文件了' in str(p.messages)
        else:
            h._execute_tool_calls.assert_not_awaited()
        assert stopped==[True] and len(events)==1+int(twice or order=="updated")
        assert transfers.count('saved')==1
        if mixed:
            replies={m['tool_call_id']:json.loads(m['content']).get('status')
                     for m in saved['_task_followup_input_checkpoint']['messages'] if m['role']=='tool'}
            calls={call['id']:call['function']['name'] for m in saved['_task_followup_input_checkpoint']['messages']
                   if m.get('role')=='assistant' for call in m.get('tool_calls') or []}
            assert calls.keys()==replies.keys()
            if refusal.startswith('reject'):
                assert len(replies)==5
                assert list(replies.values()).count('superseded')==2
                assert list(replies.values()).count(None)==1  # Original unavailable-tool rejection.
            attempt=saved['_task_followup_input_checkpoint']['_task_resume_attempt']
            resume_id=attempt['call_id']
            assert calls[resume_id]=='resume_task_execution' and replies[resume_id]=='resuming'
            assert list(replies.values()).count('resuming')==1
            assert list(replies.values()).count('pending_handoff')==(2 if order in (
                'middle','reordered','sum','limited') else 1)
        if not route.startswith('resume') and when!='after_model':
            history=saved['_task_followup_input_checkpoint']['_content_response_v1']
            assert history['phase']=='superseded' and history['calls'][0]['name']=='generate_image'
        assert not r.task_execution_state.operations
        assert co.catalog(r.task_execution_state,for_model=True)[0]['items'][1]['awaiting_confirmation']
        with connect(new) as c:
            assert str(c.execute('SELECT owner_task_id FROM agent_task_states WHERE root_task_id=%s',(old['task'],)).fetchone()[0])==new['task']
            assert not c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(new['task'],)).fetchone()[0]
            ledger=c.execute('SELECT tool_name,status FROM tool_invocations WHERE task_id=%s',(new['task'],)).fetchall()
            assert ledger==([('file_search','succeeded')] if read_chain else [])
            if read_chain:
                print('HANDOFF RETAIN',when,transfers,ledger,len(events))
        return
    if direct_case or multi:
        assert transfers==['saved']
        actual=[c['name'] for batch in h._execute_tool_calls.await_args_list for c in batch.args[0]]
        if revision:
            assert emitted==['read_conversation_text',co.SAVE]
            expected = sibling_names if lookup and route not in ('after_save_stop','after_save_revoked','after_save_hidden') else []
            if read_chain:
                read_chain.verify(new, expected, receipts(p.messages))
            assert actual==expected
            if route=='commentary':
                assert str(saved['_task_followup_input_checkpoint']['messages']).count('我会保留其他四项。')==1
            from services.task_execution.pending_batch import pending_calls
            assert not pending_calls(p.messages)[0]
            if route=='after_save_hidden':
                assert 'CHAT_TOOL_UNAVAILABLE' in str(receipts(p.messages))
            if route=='after_save_stop':
                assert str(p.messages).count('不要再查合同了')==1
            versions=co.catalog(r.task_execution_state)
            assert [v['revision'] for v in versions]==([2,1] if 'generate_image' in expected else [2])
            for i in range(1,6):
                item=co.load(r.task_execution_state,dict(artifact_id=versions[0]['artifact_id'],item_index=i))[2]
                assert item.blocks[0].text==('新版湖景。' if i==3 else f'原版完整内容{i}。')
            if 'generate_image' in expected:
                assert sorted(op.status for op in r.task_execution_state.operations)==(['accepted','completed'] if len(expected)>1 else ['accepted'])
            elif query_tool == 'code_execute' and expected:
                assert [op.status for op in r.task_execution_state.operations] == ['completed']
            else:
                assert not r.task_execution_state.operations
            initial=saved['_task_followup_input_checkpoint']
            attempt=initial['_task_resume_attempt']
            ids=[c['id'] for m in initial['messages'] for c in m.get('tool_calls') or []]
            assert len(ids)==len(set(ids)) and sorted(ids)==sorted(m['tool_call_id'] for m in receipts(initial['messages']))
            assert len(attempt['references'])==1
            assert next(iter(attempt['references'].values()))['item_index']==3
            assert bool(attempt['call_id'])==(scenario=='patchcontrol' or scenario[-1].isdigit())
            with connect(new) as c:
                assert not c.execute('SELECT count(*) FROM credit_transactions WHERE task_id=%s',(new['task'],)).fetchone()[0]
            return
        assert emitted.count('generate_image')==1
        expected=['file_search','generate_image'] if joined and lookup else ['generate_image']
        if narrow:
            assert sum('REQUEST_TARGET_ACTION_REQUIRED' in m['content'] for m in receipts(p.messages)) == 1
        elif scenario.startswith('combo'):
            expected.insert(0,'code_execute')
        if getattr(read_chain, 'decline_image', False):
            assert scenario.startswith('combo')
            assert sorted(actual) == ['code_execute', 'file_search']
            assert [op.status for op in r.task_execution_state.operations] == ['completed']
            read_chain.verify(new, actual, receipts(p.messages))
            return
        assert sorted(actual)==expected
        if read_chain:
            read_chain.verify(new, expected, receipts(p.messages))
        expected_ops=['accepted','completed'] if read_chain and 'code_execute' in expected else ['accepted']
        assert sorted(op.status for op in r.task_execution_state.operations)==expected_ops
        initial=saved['_task_followup_input_checkpoint']
        attempt=initial['_task_resume_attempt']
        assert len(attempt['references'])==1
        if malformed:
            rejected,=[c['id'] for m in initial['messages'] for c in m.get('tool_calls') or []
                       if c['function']['name']=='file_search' and 'query' in json.loads(c['function']['arguments'])]
            assert rejected not in attempt['call_ids']
            bad,=[m for m in receipts(initial['messages']) if m['tool_call_id']==rejected]
            assert 'MODEL_TOOL_ARGUMENTS_INVALID' in str(bad)
        assert bool(attempt['call_id'])==((scenario.startswith('combo') and scenario[-1]!='n')
                                          or ((multi or malformed) and scenario[-1].isdigit()))
        print('handoff-proof',json.dumps(dict(case=case_id,root=old['task'],owner=new['task'],
            revision=attempt['input_revision'],calls=attempt['call_ids'],digest=attempt['calls_sha256'],
            refs=sorted(attempt['references']),statuses=[json.loads(m['content']).get('status') for m in receipts(initial['messages'])],
            transfers=transfers,emitted=emitted,dispatch=actual,accepted=len(r.task_execution_state.operations),restarts=restarts)))
        messages=saved['_task_followup_input_checkpoint']['messages']
        ids=[c['id'] for m in messages for c in m.get('tool_calls') or []]
        assert len(ids)==len(set(ids)) and sorted(ids)==sorted(m['tool_call_id'] for m in receipts(messages))
        if scenario=='deniedref':
            assert sum(c['function']['name']=='code_execute' for m in messages for c in m.get('tool_calls') or [])==1
    else:
        h._execute_tool_calls.assert_awaited_once()
    proof,=r.checkpoint_base['_media_decisions_v1']['items']
    assert proof['approved_items']==([1] if change else [2]) and proof['artifact_id']==doc['artifact_id']

    if route.endswith('_after'):
        assert len(events)==1+int('before' in route)
    if change: assert stopped==[True]
    if events:
        assert proof['event_id']==str(events[-1])
    if route=='before_file':
        assert proof['attachments']==saved['_task_user_changes']['items'][0]['attachments']
    assert co.catalog(r.task_execution_state,for_model=True)[0]['items'][2]['awaiting_confirmation']


def test_model_directed_content_append_is_atomic_and_preserves_prior_native_records(content_db):
    from types import SimpleNamespace
    from services.skills.contracts import SkillCatalogMetadata
    from tests.test_model_directed_records_postgres import Registry, initial, read, connect
    f, b, s, payload = initial(content_db)
    candidate = SimpleNamespace(package_id=UUID(f['user']), catalog_metadata=SkillCatalogMetadata(task_stage={
        'output_profile': 'reference-prompts-v1',
    }))
    skills = SimpleNamespace(directory={'planner': candidate}, active={'planner': SimpleNamespace(revision='v1', body_sha256='a' * 64)})
    runtime = SimpleNamespace(task_id=f['task'], task_bootstrap=b, task_execution_state=s, checkpoint_base={}, skill_runtime=skills)
    import json
    call = {'name': 'save_task_text', 'id': 'save-five',
            'arguments': json.dumps({'document': {'items': [
                {'title':str(i),'blocks':[{'title':'方案','purpose':'display','text':'完整稿件'+str(i)},{'title':'提示词','purpose':'input','text':'执行内容'+str(i)}]} for i in range(5)]}})}
    proposed, artifact, _, _ = co.save(runtime, call, Registry())
    with connect(f) as c:
        assert save(c, f, {**payload, '_task_execution': proposed.model_dump(mode='json')},
                    expected=s.revision)['outcome'] == 'saved'
    stored, checkpoint = read(f)
    assert stored == checkpoint['_task_execution']
    assert stored['root_task_id'] == f['task']
    assert stored['artifacts'][-1]['id'] == artifact.id
    assert stored['call_bindings'][0] == s.call_bindings[0].model_dump(mode='json')
