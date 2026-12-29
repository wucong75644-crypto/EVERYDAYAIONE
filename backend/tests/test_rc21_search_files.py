"""RC21 tools 41–45. Synthetic files and fake HTTP clients only."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services.agent import data_query_cache as cache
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


@pytest.mark.parametrize("name", ["file_search", "file_analyze"])
def test_explicit_current_never_widens(name):
    with pytest.raises(ResourceAccessError):
        ResourceSelections().scope(SimpleNamespace(), name, {"scope": "current"}, None)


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


@pytest.mark.asyncio
async def test_csv_repairs_missing_and_invalid_metadata(tmp_path):
    source = tmp_path / "synthetic.csv"
    source.write_text("item,quantity\na,1\nb,2\n")
    async def convert():
        return Path((await cache.ensure_parquet_cache_csv(str(source), str(tmp_path)))[0])
    parquet = await convert()
    meta = parquet.with_suffix(".meta.json")
    for invalid in (None, "{", '{"version": 2}'):
        if invalid is None:
            meta.unlink()
        else:
            meta.write_text(invalid)
        assert await convert() == parquet
        assert "quantity" in meta.read_text()


@pytest.mark.asyncio
async def test_excel_incomplete_publication_rebuilds_under_lock(tmp_path):
    import asyncio
    from openpyxl import Workbook
    from services.agent.file_ai_decision import AIDecision, ColumnSemantic

    source = tmp_path / "synthetic.xlsx"
    book = Workbook()
    for row in (["item", "amount"], ["a", 1], ["b", 2], ["c", 3]):
        book.active.append(row)
    book.save(source)
    book.close()
    decision = AIDecision(header_row=1, data_start_row=2, column_semantics=[
        ColumnSemantic(letter="A", business_name="item", semantic_type="id"),
        ColumnSemantic(letter="B", business_name="amount", semantic_type="amount")])

    async def convert():
        return Path((await cache.ensure_parquet_cache(str(source), None, str(tmp_path)))[0])

    with patch("services.agent.file_ai_judge.adjudicate", AsyncMock(return_value=decision)) as judge:
        with patch.object(cache, "_enrich_meta_v2", side_effect=OSError("interrupted")):
            with pytest.raises(OSError, match="interrupted"):
                await convert()
        assert not list(tmp_path.glob("*.snapshot"))
        parquet = await convert()
        meta = parquet.with_suffix(".meta.json")
        meta.unlink()
        judge.reset_mock()
        assert await asyncio.gather(convert(), convert()) == [parquet, parquet]
        assert judge.await_count == 1
        assert "amount" in meta.read_text()
        assert await convert() == parquet
        assert judge.await_count == 1


def test_metadata_write_failure_preserves_previous_file(tmp_path):
    from services.agent.file_meta import write_file_meta
    from services.agent.file_meta.dataclass import FileMeta

    parquet = tmp_path / "example.parquet"
    meta = parquet.with_suffix(".meta.json")
    meta.write_text("previous")
    with patch.object(Path, "replace", side_effect=OSError("write failure")):
        with pytest.raises(OSError, match="write failure"):
            write_file_meta(str(parquet), FileMeta())
    assert meta.read_text() == "previous"
    assert list(tmp_path.iterdir()) == [meta]


def test_current_manifest_must_survive_until_execution(tmp_path):
    from services.handlers.resource_manifest import ResourceAsset, ResourceManifest
    from services.tools.file_calls import resolve_file_call

    (tmp_path / "a.csv").write_text("id\n1\n")
    asset = ResourceAsset("id", "a.csv", "a.csv", "text/csv", 5, "")
    owner = SimpleNamespace(resource_manifest=ResourceManifest("t", "i", (asset,), "input"))
    files = SimpleNamespace(workspace_root=tmp_path, resolve_safe_path=lambda name: tmp_path / name)
    prepared = resolve_file_call(owner, "file_analyze", {"path": "a.csv", "scope": "current"}, files=files)
    owner.resource_manifest = None
    with pytest.raises(ResourceAccessError, match="RESOURCE_ACTION_DENIED"):
        prepared.recheck_access()
