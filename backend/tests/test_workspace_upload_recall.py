"""Cold workspace search must recover authorized uploads without chat attachments."""
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import UploadFile
from PIL import Image
from starlette.datastructures import Headers

from api.routes import file_upload, image
from core.config import get_settings
from core.exceptions import ValidationError
from services.agent import file_path_cache
from services.agent.tool_executor import ToolExecutor
from services.file_resources import FileTargetResolver
from services.tools.resource_access import listing_references
from tests.test_file_target_execution import fixture
from tests.test_resource_scope_continuity import empty, grant
from tests.tool_runtime_support import IdentityDB


def _sample(extension, index):
    if extension == "csv":
        return f"商品,数量\n红笔,{index}\n".encode()
    buffer = BytesIO()
    Image.new("RGB", (16, 16), (index, 1, 1)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("route,extension,mime", [
    (file_upload, "csv", "text/csv"),
    (file_upload, "png", "image/png"),
    (image, "png", "image/png"),
])
@pytest.mark.parametrize("mode", ["owner", "one_path", "other_user", "other_org"])
@pytest.mark.parametrize("full_name", [False, True], ids=["keyword", "original_filename"])
async def test_workspace_upload_recall(fixture, monkeypatch, route, extension, mime, mode, full_name):
    previous, files, _ = fixture
    monkeypatch.setattr(route, "record_user_activity", Mock())
    monkeypatch.setattr(route, "register_web_upload_best_effort", Mock())
    oss = SimpleNamespace(
        sync_workspace_file=AsyncMock(return_value=f"https://cdn.invalid/sample.{extension}"),
        sync_workspace_thumbnail=AsyncMock(return_value=None),
    )
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: oss)
    handler = image.upload_image if route is image else file_upload.upload_file
    owner = SimpleNamespace(user_id="u1", org_id="o1")
    name = f"红笔销售.{extension}"
    originals = {}
    for index in (1, 2):
        raw = _sample(extension, index)
        upload = UploadFile(BytesIO(raw), filename=name, headers=Headers({"content-type": mime}))
        response = await handler(owner, Mock(), upload)
        path = response.workspace_path
        assert path not in originals
        originals[path] = raw
    for path, raw in originals.items():
        assert (Path(files.workspace_root) / path).read_bytes() == raw

    # No attachment manifest, listing receipt, or name cache crosses conversations.
    monkeypatch.setattr(file_path_cache, "_caches", {})
    user = "u2" if mode == "other_user" else owner.user_id
    org = "o2" if mode == "other_org" else owner.org_id
    current = ToolExecutor(IdentityDB(user, org), user, str(uuid4()), org)
    assert current.conversation_id != previous.conversation_id
    empty(current)
    expected = set(originals) if mode == "owner" else set()
    if mode == "one_path":
        allowed = next(iter(originals))
        current.resource_access_boundary = grant(paths=(allowed,))
        expected = {allowed}

    result = await current.execute("file_search", {
        "scope": "workspace", "keyword": name if full_name else "红笔销售",
    })
    assert {path for path in originals if path in result.summary} == expected
    refs = listing_references(result.summary)
    assert len(refs) == len(expected)
    if expected:
        resolver = FileTargetResolver(current, files, scope="workspace", action="read")
        recovered = {}
        for ref in refs:
            target = resolver.resolve(ref)
            target.validate()
            key = target.path.relative_to(files.workspace_root).as_posix()
            recovered[key] = target.path.read_bytes()
            assert f"大小：{len(recovered[key])} 字节" in result.summary
        assert recovered == {path: originals[path] for path in expected}


@pytest.fixture
def image_oss(monkeypatch):
    monkeypatch.setattr(image, "record_user_activity", Mock())
    monkeypatch.setattr(image, "register_web_upload_best_effort", Mock())
    oss = SimpleNamespace(
        sync_workspace_file=AsyncMock(return_value="https://cdn.invalid/sample.png"),
        sync_workspace_thumbnail=AsyncMock(return_value=None),
    )
    monkeypatch.setattr("services.oss_service.get_oss_service", lambda: oss)
    return oss


@pytest.mark.parametrize("prefix", ["", "data:image/png;base64,"])
async def test_base64_cold_recall(fixture, image_oss, monkeypatch, prefix):
    _, files, _ = fixture
    raw = _sample("png", 7)
    response = await image.upload_image(
        SimpleNamespace(user_id="u1", org_id="o1"), Mock(), file=None,
        image_data=prefix + b64encode(raw).decode("ascii"),
    )
    assert response.mime_type == "image/png"
    assert response.workspace_path.endswith(".png")
    image_oss.sync_workspace_file.assert_awaited_once()
    monkeypatch.setattr(file_path_cache, "_caches", {})
    current = ToolExecutor(IdentityDB(), "u1", str(uuid4()), "o1")
    empty(current)
    result = await current.execute("file_search", {"scope": "workspace", "keyword": "image"})
    assert response.workspace_path in result.summary
    ref, = listing_references(result.summary)
    target = FileTargetResolver(current, files, scope="workspace", action="read").resolve(ref)
    target.validate()
    assert target.path == Path(files.workspace_root) / response.workspace_path
    assert target.path.read_bytes() == raw


async def test_base64_workspace_disabled(fixture, image_oss, monkeypatch):
    _, files, _ = fixture
    root = Path(files.workspace_root)
    before = set(root.rglob("*"))
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", False)
    url = "https://cdn.invalid/legacy.png"
    upload = AsyncMock(return_value=url)
    monkeypatch.setattr(image.StorageService, "upload_base64_image", upload)
    data = "data:image/png;base64," + b64encode(_sample("png", 7)).decode("ascii")
    response = await image.upload_image(
        SimpleNamespace(user_id="u1", org_id="o1"), Mock(), file=None, image_data=data,
    )
    upload.assert_awaited_once_with(user_id="u1", org_id="o1", base64_data=data)
    assert response.url == url and not response.workspace_path
    image_oss.sync_workspace_file.assert_not_awaited()
    assert set(root.rglob("*")) == before


async def test_base64_rejects_disguised_csv(fixture, image_oss):
    _, files, _ = fixture
    root = Path(files.workspace_root)
    before = set(root.rglob("*"))
    with pytest.raises(ValidationError):
        await image.upload_image(
            SimpleNamespace(user_id="u1", org_id="o1"), Mock(), file=None,
            image_data="data:image/png;base64," + b64encode(_sample("csv", 2)).decode("ascii"),
        )
    image_oss.sync_workspace_file.assert_not_awaited()
    assert set(root.rglob("*")) == before
