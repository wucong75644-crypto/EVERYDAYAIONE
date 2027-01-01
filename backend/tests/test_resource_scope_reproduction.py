"""Search results resolve to the original file, without another search or conversion."""
import re

import pytest

from services.file_resources import FileTargetResolver
from services.handlers.resource_manifest import ResourceManifest
from tests.test_file_target_execution import fixture


@pytest.mark.parametrize("selector", ["path", "file_id", "resource_ref"])
async def test_production_search_to_original_file(fixture, selector):
    e, files, create = fixture
    e.resource_manifest = ResourceManifest("t", "m", (), "input_message")
    original = create("downloads/report.csv")
    found = str(await e.execute("file_search", {"scope": "workspace", "keyword": "report"}))
    args = {selector: {"path": "downloads/report.csv",
        "file_id": re.search(r"fid_[a-z0-9]{8}", found)[0],
        "resource_ref": re.search(r"fref1_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", found)[0]}[selector]}
    assert "downloads/report.csv" in found
    assert FileTargetResolver(e, files).resolve(args[selector]).path == original


async def test_production_root_to_directory_without_repeating_scope(fixture):
    e, _, create = fixture
    e.resource_manifest = ResourceManifest("t", "m", (), "input_message")
    create("downloads/report.csv")
    await e.execute("file_search", {"scope": "workspace"})
    assert "report.csv" in str(await e.execute("file_search", {"path": "downloads/"}))
