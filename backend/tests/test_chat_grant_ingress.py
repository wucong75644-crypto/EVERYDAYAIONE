"""Authenticated chat grants stay bound to one original message."""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from schemas.message import GenerateRequest, TextPart
from services.handlers.chat.actor_enqueue import enqueue_web_chat
from services.task_execution.chat_grant import ImageGrant
from tests.test_chat_actor_enqueue import _Handler, _metadata

GRANT = dict(source_message_id=str(uuid4()), max_images=2, max_credits=40, items=[1, 3])
TARGET = {'source_message_id': GRANT['source_message_id'], 'digest': 'test-target'}


def request(**overrides):
    data = dict(client_request_id='req', client_task_id='task', generation_type='chat',
                content=[TextPart(text='确认生成')], params=dict(permission_mode='auto', image_grant=GRANT))
    return GenerateRequest.model_validate({**data, **overrides})


@pytest.mark.parametrize('invalid', [
    dict(operation='retry'), dict(generation_type='image'), dict(client_task_id=None),
    dict(content=[TextPart(text='')]), dict(content=[TextPart(text='1'), TextPart(text='2')]),
    dict(params=dict(permission_mode='plan', image_grant=GRANT)),
    dict(params=dict(permission_mode='auto', image_grant=GRANT, content='替换消息')),
    dict(params=dict(permission_mode='auto', image_grant=GRANT, delivery_context={'image_grant': GRANT})),
    dict(content=[TextPart(text='授权', content_artifact_id='prior')]),
    dict(params=dict(permission_mode='auto', image_grant={**GRANT, 'items': [1, 1]})),
    dict(params=dict(permission_mode='auto', image_grant={**GRANT, 'max_credits': True})),
])
def test_no_grant_outside_current_text(invalid):
    assert request().params['image_grant'] == GRANT
    with pytest.raises(ValidationError):
        request(**invalid)


@pytest.mark.asyncio
async def test_original_grant_only_in_bound_delivery(monkeypatch):
    monkeypatch.setattr('services.handlers.chat.actor_enqueue._publish_wakeup', AsyncMock())
    handler, metadata = _Handler(), _metadata()
    metadata.image_grant = ImageGrant.model_validate(GRANT)
    metadata.image_target = TARGET
    await enqueue_web_chat(handler=handler, external_task_id='client-1', message_id='msg',
                           conversation_id='conv', user_id='user', model_id='auto', content=request().content,
                           params=dict(operation='send', permission_mode='auto'), metadata=metadata,
                           task_protocol='model_directed')
    payload = handler.db.calls[0][1]
    grant = payload['p_delivery_context'].obj['image_grant']
    data = payload['p_task_data'].obj
    assert 'image_grant' not in data['request_params']
    assert grant['task_id'] == data['id'] and grant['input_message_id'] == metadata.input_message_id
    assert grant['scope'] == GRANT and grant['target'] == TARGET


@pytest.mark.asyncio
@pytest.mark.parametrize('grant', [GRANT, None, {'max_images': 2}])
async def test_reject_steer_grant_before_admission_and_replay(monkeypatch, grant):
    from api.routes import ws
    db = MagicMock(side_effect=AssertionError('must not enqueue or replay'))
    monkeypatch.setattr(ws, 'get_db', db)
    send = AsyncMock()
    monkeypatch.setattr(ws.ws_manager, 'send_to_connection', send)
    payload = dict(task_id='web-id', conversation_id='conv', message='确认生成',
                   request_id=str(uuid4()), image_grant=grant)
    for retry in (False, True):
        await ws._handle_message('conn', 'user', dict(type='user_steer',
            payload={**payload, 'retry': retry}), org_id=None)
        assert send.await_args.args[1]['payload']['outcome'] == 'unconfirmed'
    payload.pop('request_id')
    await ws._handle_message('conn', 'user', dict(type='user_steer', payload=payload), org_id=None)
    assert send.await_args.args[1]['payload']['code'] == 'IMAGE_GRANT_REQUIRES_COMPLETED_DRAFT'
    db.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', ['user', 'group', 'stale'])
async def test_http_dispatch_grant_before_message_and_actor(monkeypatch, scope):
    from functools import partial
    from api.routes import message
    from core.config import get_settings
    from core.exceptions import AppException
    from schemas.message import GenerationType
    from services.handlers.chat_handler import ChatHandler
    from services.skills.retry import SkillIntent
    from tests.test_message_routes import _make_request, _make_message, OrgContext
    db, handler = MagicMock(), _Handler()
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = {
        'scope_type': 'user' if scope == 'stale' else scope, 'user_id': 'u1', 'org_id': None}
    snapshot = MagicMock(return_value=TARGET)
    if scope == 'stale':
        snapshot.side_effect = ValueError('IMAGE_GRANT_TARGET_CHANGED')
    monkeypatch.setattr('services.task_execution.chat_grant.snapshot', snapshot)
    monkeypatch.setattr('services.task_execution.user_control.scope_database', MagicMock())
    handler.start = partial(ChatHandler.start, handler)
    monkeypatch.setattr(get_settings(), 'agent_task_execution_enabled', True)
    monkeypatch.setattr(get_settings(), 'agent_task_model_directed_enabled', True)
    monkeypatch.setattr('services.handlers.chat.actor_enqueue._publish_wakeup', AsyncMock())
    monkeypatch.setattr('services.skills.retry.capture_intent', AsyncMock(return_value=SkillIntent(task_mode='smart')))
    monkeypatch.setattr(message, 'get_handler', MagicMock(return_value=handler))
    monkeypatch.setattr(message, 'resolve_generation_context', AsyncMock(return_value=GenerationType.CHAT))
    service = MagicMock(get_conversation=AsyncMock(return_value={'id': 'c1'}))
    monkeypatch.setattr(message, 'get_conversation_service', MagicMock(return_value=service))
    create = AsyncMock(return_value=_make_message('user-msg'))
    monkeypatch.setattr(message, 'create_user_message', create)
    monkeypatch.setattr(message, 'prepare_assistant_message', AsyncMock(return_value=('reply', _make_message('reply'))))
    monkeypatch.setattr(message, 'record_user_activity', MagicMock())
    body = request(model='auto', assistant_message_id='reply')
    run = message._do_generate_message(request=_make_request(), conversation_id='c1', body=body,
                                       ctx=OrgContext(user_id='u1'), db=db, user_id='u1')
    if scope != 'user':
        with pytest.raises(AppException) as caught:
            await run
        assert caught.value.code == ('IMAGE_GRANT_SCOPE' if scope == 'group' else 'IMAGE_GRANT_TARGET_CHANGED')
        create.assert_not_awaited()
        assert not handler.db.calls
        return
    assert (await run).task_id == body.client_task_id
    payload = handler.db.calls[0][1]
    assert payload['p_delivery_context'].obj['image_grant']['input_message_id'] == 'user-msg'
    assert payload['p_delivery_context'].obj['image_grant']['target'] == TARGET
    snapshot.assert_called_once()
    assert 'image_grant' not in body.params
    assert 'image_grant' not in payload['p_task_data'].obj['request_params']
