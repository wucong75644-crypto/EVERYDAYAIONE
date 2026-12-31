"""Exercise the native submission boundary with a synthetic HTTP transport."""
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from services.adapters.kie.client import KieAPIError, KieClient
from services.adapters.factory import DEFAULT_IMAGE_MODEL_ID
from services.adapters.kie.client import KieSubmissionUncertainError
from services.adapters.kie.image_adapter import KieImageAdapter


@pytest.mark.parametrize("references", [True, False])
@pytest.mark.parametrize("code,order", [
    (200, "a" * 100), (200, "a" * 101), (200, "unknown"), (200, ""), (200, " "),
    (200, " x"), (200, "x\t"), (200, None), (200, 123), (400, None),
])
async def test_native_image_receipt(monkeypatch, code, order, references):
    client = KieClient(api_key="synthetic")
    http = AsyncMock()
    http.post.return_value = httpx.Response(200, json={
        "code": code, "msg": "response", "data": {"taskId": order} if code == 200 else None,
    })
    monkeypatch.setattr(client, "_get_client", AsyncMock(return_value=http))
    shadow = Mock()
    monkeypatch.setattr(client, "_schedule_shadow_upload", shadow)
    precise = Mock()
    monkeypatch.setattr("services.adapters.kie.chat_shadow.schedule", precise)
    kwargs = {"_chat_reference_hashes": []} if references else {}
    call = KieImageAdapter(client, DEFAULT_IMAGE_MODEL_ID).generate(
        prompt="item", wait_for_result=False, _chat_image_single_submit=True, **kwargs)
    uncertain = KieSubmissionUncertainError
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
    assert precise.call_count == int(accepted and references)
    assert shadow.call_count == int(accepted and not references)
