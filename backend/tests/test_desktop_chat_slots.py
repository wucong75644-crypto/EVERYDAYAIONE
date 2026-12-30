"""Desktop chat shares website slots until ASGI response completion."""
from unittest.mock import AsyncMock

import pytest

from core.exceptions import TaskQueueFullError
from tests import test_desktop_chat as chat

system = chat.system


@pytest.mark.parametrize('stream', [True, False])
@pytest.mark.parametrize('failure', [None, 'full', 'redis', 'offline', 'upstream'])
def test_chat_slot_lifecycle(system, monkeypatch, stream, failure):
    limiter = AsyncMock()
    monkeypatch.setattr('api.deps.get_task_limit_service',
                        AsyncMock(return_value=None if failure == 'offline' else limiter))
    system.client.app.state.desktop_image_queue = object()
    if failure == 'full':
        limiter.acquire_image_slot.side_effect = TaskQueueFullError(15, 15)
    if failure == 'redis':
        limiter.acquire_image_slot.side_effect = TimeoutError()
    if failure == 'upstream':
        system.status = 400
        system.error_body = {'error': {'code': 'InvalidParameter'}}
    response = system.client.post(chat.PATH, json=dict(chat.QUESTION, stream=stream))
    if failure in ('full', 'redis', 'offline'):
        assert response.status_code == (429 if failure == 'full' else 503)
        system.ledger.reserve.assert_not_called()
        assert not system.posted
    elif not failure:
        assert response.status_code == 200
    else:
        assert response.status_code == 502 or 'event: error' in response.text
    if failure != 'offline':
        slot = response.headers['X-Request-Id']
        limiter.acquire_image_slot.assert_awaited_once_with('employee', 'desktop-chat', slot, 'company')
        limiter.release.assert_awaited_once_with('employee', 'desktop-chat', 'company', slot)
