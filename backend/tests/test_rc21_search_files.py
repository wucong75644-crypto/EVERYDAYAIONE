"""RC21 tools 41–45. Synthetic files and fake HTTP clients only."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services.agent.web_search.contracts import SearchProviderError
from services.agent.web_search.service import search_web
from services.file_query_extensions import FileQueryExtensionsMixin
from services.tools.resource_access import ResourceAccessError, ResourceSelections, manifest_matches


@pytest.mark.asyncio
async def test_provider_attempts_and_clipped_answer():
    settings = SimpleNamespace(web_search_provider="doubao", web_search_ark_api_key="stub",
        web_search_ark_base_url="https://example.invalid", web_search_ark_model="stub",
        kie_api_key="stub", dashscope_api_key="stub", dashscope_base_url="https://example.invalid",
        intent_router_model="stub")
    client = AsyncMock()
    client.__aenter__.return_value = client
    payload = {"status": "completed", "output": [
        {"type": "web_search_call", "action": {"query": "q"}},
        {"type": "message", "content": [{"type": "output_text", "text": "a" * 8001,
         "annotations": [{"type": "url_citation", "url": "https://example.org/",
          "title": "Source", "start_index": 0, "end_index": 1}]}]}]}
    client.post.return_value = SimpleNamespace(status_code=200, json=lambda: payload)
    with patch("core.config.get_settings", return_value=settings), patch("httpx.AsyncClient", return_value=client):
        result = await search_web("q", timeout=5)
        assert result.status == "partial" and result.answer_truncated
        assert result.provider_attempts == client.post.await_count == 1
        settings.web_search_provider = "legacy"
        client.post.side_effect = OSError()
        with pytest.raises(SearchProviderError) as exc:
            await search_web("q", timeout=5)
        assert exc.value.provider_attempts == client.post.await_count - 1 == 2


def test_explicit_current_never_widens():
    with pytest.raises(ResourceAccessError):
        ResourceSelections().scope(SimpleNamespace(), "file_search", {"scope": "current"}, None)


@pytest.mark.asyncio
async def test_list_limit_counts_only_visible_entries(tmp_path):
    owner = SimpleNamespace(resolve_safe_path=lambda path: tmp_path)
    for i in range(201):
        (tmp_path / str(i)).touch()
    for count in (199, 200, 201):
        result = await FileQueryExtensionsMixin.file_list_entries(owner, path_filter=lambda p: int(p.name) < count)
        assert len(result["files"]) == min(count, 200)
        assert result["truncated"] == (count > 200)


def test_current_directory_forms():
    asset = SimpleNamespace(workspace_path="reports/a.csv", name="a.csv")
    manifest = SimpleNamespace(assets=[asset])
    access = SimpleNamespace(permits=lambda *_: True)
    for path in ("reports", "reports/"):
        assert manifest_matches(manifest, {"path": path}, access) == [asset]
        assert not manifest_matches(manifest, {"path": path, "keyword": "reports"}, access)


def test_current_manifest_must_survive_until_execution(tmp_path):
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
    from services.tools.file_calls import resolve_file_call

    (tmp_path / "a.csv").write_text("id\n1\n")
    asset = ResourceAsset("id", "a.csv", "a.csv", "text/csv", 5, "")
    owner = SimpleNamespace(resource_manifest=ResourceManifest("t", "i", (asset,), "input"))
    files = SimpleNamespace(workspace_root=tmp_path, resolve_safe_path=lambda name: tmp_path / name)
    prepared = resolve_file_call(owner, "file_search", {"path": "a.csv", "scope": "current"}, files=files)
    owner.resource_manifest = None
    with pytest.raises(ResourceAccessError, match="RESOURCE_ACTION_DENIED"):
        prepared.recheck_access()
