"""Exercise the native submission boundary with a synthetic HTTP transport."""
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from services.adapters.kie.client import KieAPIError, KieClient
from services.adapters.kie.video_adapter import KieVideoAdapter, KieVideoSubmissionUncertainError
from services.task_execution.video_operations import CHAT_VIDEO_MODEL_ID


@pytest.mark.parametrize("code,order", [
    (200, "a" * 100), (200, "a" * 101), (200, "unknown"), (200, ""), (200, " "),
    (200, " x"), (200, "x\t"), (200, None), (200, 123), (400, None),
])
async def test_native_video_receipt(monkeypatch, code, order):
    client = KieClient(api_key="synthetic")
    http = AsyncMock()
    http.post.return_value = httpx.Response(200, json={
        "code": code, "msg": "response", "data": {"taskId": order} if code == 200 else None,
    })
    monkeypatch.setattr(client, "_get_client", AsyncMock(return_value=http))
    shadow = Mock()
    monkeypatch.setattr(client, "_schedule_shadow_upload", shadow)
    observer = AsyncMock()
    call = KieVideoAdapter(client, CHAT_VIDEO_MODEL_ID).generate(
        prompt="item", duration_seconds=10, aspect_ratio="landscape", wait_for_result=False,
        _chat_video_single_submit=True, _native_video_observer=observer)
    uncertain = KieVideoSubmissionUncertainError
    accepted = order == "a" * 100
    if accepted:
        assert (await call).task_id == order
    elif code == 400:
        with pytest.raises(KieAPIError) as rejected:
            await call
        assert rejected.value.status_code == 400 and not isinstance(rejected.value, uncertain)
    else:
        with pytest.raises(uncertain):
            await call
    http.post.assert_awaited_once()
    shadow.assert_not_called()
    phases = [event.args[0] for event in observer.await_args_list]
    assert phases == (["dispatch", "accepted"] if accepted else ["dispatch"])
    if accepted:
        assert observer.await_args.kwargs["external_task_id"] == order
