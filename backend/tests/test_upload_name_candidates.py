"""Original upload names are discovery hints only, never file identities."""
import pytest

from services.agent.tool_result_cache import ToolResultCache
from services.file_resources import FileTargetError, FileTargetResolver
from services.tools.resource_access import listing_references
from tests.test_file_target_execution import fixture
from tests.test_resource_scope_continuity import empty, grant


@pytest.mark.parametrize("args", [
    {"path": "商品.夏.csv"}, {"keyword": "商品.夏.csv"}, {"file_pattern": "商品.夏.csv"},
    {"file_pattern": "上传/*/商品.*.csv"}, {"file_pattern": "*夏.csv", "keyword": "夏.csv"},
])
async def test_candidates_share_inventory_revalidation(fixture, args):
    owner, files, create = fixture
    empty(owner)
    cache = ToolResultCache()
    original_args = dict(args)
    first = create("上传/01/商品.夏_abcdef.csv")

    async def search():
        return await owner.tool_runtime.execute("file_search", args, cache=cache)

    assert first.name in (await search()).raw.summary
    assert (await search()).execution.cached
    second = create("上传/02/商品.夏_012345.csv")
    result = await search()
    assert not result.execution.cached
    refs = listing_references(result.raw.summary)
    resolver = FileTargetResolver(owner, files)
    assert {resolver.resolve(ref).path for ref in refs} == {first, second}
    second.unlink()
    assert second.name not in (await search()).raw.summary
    assert args == original_args


async def test_literal_name_cannot_widen_or_select_a_file(fixture):
    owner, files, create = fixture
    empty(owner)
    name = "商品[1]*?.png"
    source = create("上传/商品[1]*?_abcdef.png")
    create("上传/商品123_123456.png")
    create("私人/商品[1]*?_123456.png")
    owner.resource_access_boundary = grant(actions=("list",), directories=("上传",))
    result = await owner.execute("file_search", {"path": name})
    assert source.name in result.summary and "123456" not in result.summary
    assert len(listing_references(result.summary)) == 1
    for action in ("read", "delete"):
        with pytest.raises((FileTargetError, PermissionError)):
            FileTargetResolver(owner, files, action=action).resolve(name)
    assert source.exists()


async def test_alias_is_not_an_exact_path_or_permission(fixture):
    owner, files, create = fixture
    empty(owner)
    original = create("上传/report_abcdef.csv")
    for action in ("read", "delete"):
        with pytest.raises(FileTargetError, match="RESOURCE_NOT_FOUND"):
            FileTargetResolver(owner, files, action=action).resolve("report.csv")
    for args in ({"path": "上传/report.csv"}, {"path": "report.csv", "scope": "current"}):
        error = await owner.tool_runtime.execute("file_search", args)
        assert error.is_failure and original.name not in str(error.raw)
    exact = create("report.csv")
    actual = await owner.execute("file_search", {"path": "./" + exact.name})
    assert exact.name in actual.summary and original.name not in actual.summary

@pytest.mark.parametrize("variant", [
    "report_abcde.csv", "report_1234567.csv", "report_abcdef_2.csv",
    "report_AAAAAA.csv", "report_ghijkl.csv", "report-123456.csv",
])
async def test_only_upload_naming_convention_adds_a_hint(fixture, variant):
    owner, _, create = fixture
    create(variant)
    result = await owner.execute("file_search", {"keyword": "report.csv", "scope": "workspace"})
    assert not listing_references(result.summary)
    assert variant not in result.summary


async def test_limited_inventory_cannot_leak_other_aliases_on_cache_hit(fixture):
    owner, _, create = fixture
    empty(owner)
    cache = ToolResultCache()
    first = create("A/report_123456.csv")
    second = create("B/report_abcdef.csv")
    for allowed, hidden in ((first, second), (second, first)):
        owner.resource_access_boundary = grant(actions=("list",), directories=(allowed.parent.name,))
        result = await owner.tool_runtime.execute("file_search", {"path": "report.csv"}, cache=cache)
        assert allowed.name in result.raw.summary and hidden.name not in result.raw.summary
        assert len(listing_references(result.raw.summary)) == 1

@pytest.mark.parametrize("query", ["report.csv", "RePort.CSV", "re-port.csv", "ｒｅｐｏｒｔ.csv"])
async def test_bare_namesake_never_selects_the_real_file(fixture, query):
    owner, files, create = fixture
    empty(owner)
    exact = create("report.csv")
    cache = ToolResultCache()

    async def bare():
        return await owner.tool_runtime.execute("file_search", {"path": query}, cache=cache)

    assert (await bare()).raw.status == "success"
    alias = create("上传/REPORT_123abc.csv")
    result = await bare()
    assert not result.execution.cached
    refs = listing_references(result.raw.summary)
    assert len(refs) == 2
    resolver = FileTargetResolver(owner, files)
    assert {resolver.resolve(ref).path for ref in refs} == {exact, alias}
    assert (await bare()).execution.cached
    for action in ("read", "delete"):
        assert FileTargetResolver(owner, files, action=action).resolve("./report.csv").path == exact
    selected = await owner.execute("file_search", {"path": "./report.csv"})
    assert alias.name not in selected.summary and exact.name in selected.summary
    alias.unlink()
    assert alias.name not in (await bare()).raw.summary
