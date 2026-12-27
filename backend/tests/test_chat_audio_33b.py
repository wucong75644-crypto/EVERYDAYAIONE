"""Isolated recording authorization and native payload at the provider boundary."""
import io
import wave
from unittest.mock import AsyncMock

import pytest

from tests.test_chat_gateway_retry_integration import environment
from core.config import get_settings
from core.exceptions import AppException
from schemas.message import GenerateRequest, serialize_content_parts
from services.adapters.google.chat_adapter import GoogleChatAdapter
from services.audio_service import save_recording, read_recording, MAX_BYTES
from services.chat_audio import authorize_recording, mark_recording, provider_recording


def recording_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(b"\x01\x00" * 48000)
    return output.getvalue()


@pytest.fixture
def recordings(monkeypatch, tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(get_settings(), "audio_storage_root", str(root))
    return root


def test_development_requires_explicit_isolation(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "audio_storage_root", None)
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path / "workspace"))
    home = tmp_path / "app-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    with pytest.raises(AppException, match="未配置"):
        save_recording("u", "o", recording_bytes())
    assert not list(home.iterdir())
    monkeypatch.setenv("APP_ENV", "development")
    url = save_recording("u", "o", recording_bytes())["audio_url"]
    assert read_recording("u", "o", url)[1] == 3
    assert not (tmp_path / "workspace").exists()


def test_invalid_audio_and_storage(recordings, monkeypatch, tmp_path):
    for data in (b"", b"text", recording_bytes()[:-1], b"0" * (MAX_BYTES + 1)):
        with pytest.raises(AppException):
            save_recording("u", "o", data)
    assert not list(recordings.iterdir())
    settings = get_settings()
    monkeypatch.setattr(settings, "file_workspace_root", str(recordings))
    with pytest.raises(AppException):
        save_recording("u", "o", recording_bytes())
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path / "workspace"))
    alias = tmp_path / "alias"
    alias.symlink_to(recordings, target_is_directory=True)
    monkeypatch.setattr(settings, "audio_storage_root", str(alias))
    with pytest.raises(AppException):
        save_recording("u", "o", recording_bytes())


def test_original_recording_authorization_and_integrity(recordings):
    data = recording_bytes()
    result = save_recording("u", "o", data)
    url = result["audio_url"]
    assert result["duration"] == 3 and url.startswith("/audio/recordings/")
    for owner in (("u", "other"), ("other", "o"), ("u", None)):
        with pytest.raises(AppException):
            read_recording(*owner, url, remove=True)
    for bad in ("https://example.org" + url, url + "?x=1", url + "/.."):
        with pytest.raises(AppException):
            read_recording("u", "o", bad)
    assert read_recording("u", "o", url) == (data, 3)
    actual, = recordings.glob("*/*")
    alias = recordings / "copy"
    alias.hardlink_to(actual)
    with pytest.raises(AppException):
        read_recording("u", "o", url)
    alias.unlink()
    actual.write_bytes(data[:-2] + b"00")
    with pytest.raises(AppException):
        read_recording("u", "o", url)
    actual.write_bytes(data)
    assert read_recording("u", "o", url, remove=True) == (data, 3)
    with pytest.raises(AppException):
        read_recording("u", "o", url)


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-2.5-pro"])
@pytest.mark.parametrize("description", ["", "这段录音说了什么"])
async def test_google_audio_contains_exact_samples_without_history_bytes(recordings, model, description):
    data = recording_bytes()
    url = save_recording("u", "o", data)["audio_url"]
    body = GenerateRequest(model=model, generation_type="chat", content=[
        *([{"type": "text", "text": description}] if description else []),
        {"type": "audio", "url": url, "duration": 99},
    ])
    await authorize_recording(body, "u", "o")
    audio = body.content[-1]
    assert serialize_content_parts(body.content)[-1] == {"type": "audio", "url": url, "duration": 3}
    messages = [{"role": "user", "content": description}]
    mark_recording(messages, body.content)
    for target, allowed in [(model, False), ("qwen3.8-flash", True)]:
        with pytest.raises(AppException):
            await provider_recording(messages, audio, target, "u", "o", allowed=allowed)
    projected = await provider_recording(messages, audio, model, "u", "o", allowed=True)
    adapter = object.__new__(GoogleChatAdapter)
    adapter._download_media = AsyncMock(side_effect=AssertionError("No URL download"))
    wire = await adapter._convert_to_google_format(projected)
    assert wire == [{"role": "user", "parts": [
        *([{"text": description}] if description else []),
        {"inline_data": {"mime_type": "audio/wav", "data": data}},
    ]}]
    assert messages[0]["content"][-1] == {"type": "recording", "url": url}
    read_recording("u", "o", url, remove=True)
    with pytest.raises(AppException):
        await provider_recording(messages, audio, model, "u", "o", allowed=True)


@pytest.mark.parametrize("model,url", [("unknown", None), ("auto", None),
        ("qwen3.8-flash", None), ("gemini-2.5-flash", "https://example.org/audio")])
async def test_unsupported_is_rejected_before_any_task(recordings, model, url):
    body = GenerateRequest(model=model, content=[{"type": "audio",
        "url": url or save_recording("u", "o", recording_bytes())["audio_url"]}])
    with pytest.raises(AppException):
        await authorize_recording(body, "u", "o")


async def test_audio_input_catalog_opt_in():
    from api.routes.models import get_models
    from services.chat_audio import supports_audio_input
    result = await get_models(include_audio_input=True)
    assert all(m["audio_input"] == supports_audio_input(m["id"]) for m in result["models"])
    assert not any("audio_input" in m for m in (await get_models())["models"])



async def test_pure_audio_crosses_real_stream_setup_and_gateway(recordings, environment):
    from services.adapters.types import StreamChunk
    from services.handlers.chat.stream_setup import prepare_chat_stream
    from tests.test_chat_gateway_retry_integration import make_adapter
    data = recording_bytes()
    url = save_recording("user", None, data)["audio_url"]
    body = GenerateRequest(model="gemini-2.5-flash", content=[{"type": "audio", "url": url}])
    await authorize_recording(body, "user", None)
    messages = [{"role": "user", "content": ""}]
    mark_recording(messages, body.content)
    environment.handler._build_llm_messages.return_value = messages
    adapter = make_adapter(StreamChunk(content="ok"))
    environment.configure(adapter)
    p = await prepare_chat_stream(
        handler=environment.handler, content=body.content, user_id="user", conversation_id="conv",
        task_id="task", model_id=body.model, permission_mode="auto", needs_google_search=False,
        params={}, context_anchor=object(),
    )
    try:
        async for _ in p.model_gateway.stream_chat(messages=p.messages, tools=[]):
            pass
    finally:
        await p.model_gateway.close()
    wire = adapter.stream_chat.call_args.kwargs["messages"]
    parts = [item for msg in wire if msg["role"] == "user" for item in msg["content"]]
    assert [part["input_audio"]["data"] for part in parts if part["type"] == "input_audio"] == [data]
    assert not any(part["type"] == "image_url" for part in parts)
    import json
    assert url in json.dumps(p.messages)


async def test_real_google_sdk_wire_and_sanitized_failure(monkeypatch):
    import base64
    from services.adapters.google.models import GoogleAPIError
    from services.agent.observability import model_request
    adapter = GoogleChatAdapter("gemini-2.5-flash", api_key="synthetic")
    adapter.client._ensure_client()
    data = recording_bytes()
    captured = []
    diagnostics = []
    monkeypatch.setattr(model_request, "record_request", lambda payload, _: diagnostics.append(payload))
    def transport(method, path, payload, options):
        captured.append(payload)
        yield {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]}
    client = adapter.client._client._api_client
    monkeypatch.setattr(client, "request_streamed", transport)
    user = [{"role":"user","content":[{"type":"input_audio","input_audio":{"data":data,"format":"wav"}}]}]
    try:
        chunks = [c async for c in adapter.stream_chat(user)]
        assert chunks and chunks[0].content == "ok"
        payload, = captured
        part, = payload["contents"][0]["parts"]
        assert part["inlineData"]["mime_type"] == "audio/wav"
        assert base64.urlsafe_b64decode(part["inlineData"]["data"]) == data
        assert diagnostics[0]["input"][0]["parts"][0]["inline_data"] == {"mime_type":"audio/wav","bytes":len(data)}
        def invalid(*args):
            raise ValueError("invalid confidential sample")
        monkeypatch.setattr(client, "request_streamed", invalid)
        with pytest.raises(GoogleAPIError) as error:
            _ = [c async for c in adapter.stream_chat(user)]
        assert "confidential" not in str(error.value)
    finally:
        await adapter.close()
