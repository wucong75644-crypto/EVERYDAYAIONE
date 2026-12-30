"""Office conversion uses local, authorized bytes. No upstream service is involved."""
import io
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from api.deps import OrgContext, get_org_context
from api.routes import file_browse, file_office_convert as office
from core.config import get_settings
from services import oss_service
from tests.test_workspace_preview_endpoint import _build_app

ROUTE = "/files/workspace/preview/render"
NAME = "文稿/a.pptx"


class Bucket:
    def __init__(self):
        self.data = {}
        self.lookups = []

    active = True

    def object_exists(self, key):
        self.lookups.append(key)
        return key in self.data

    def get_object(self, key):
        return io.BytesIO(self.data[key])

    def put_object(self, key, data, headers):
        assert headers["x-oss-object-acl"] == "private"
        self.data[key] = data


@pytest.fixture
def preview(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "file_workspace_enabled", True)
    monkeypatch.setattr(settings, "file_workspace_root", str(tmp_path))
    bucket = Bucket()
    monkeypatch.setattr(oss_service, "get_oss_service", lambda: SimpleNamespace(bucket=bucket))
    monkeypatch.setattr(office, "_convert_to_pdf_sync", lambda source: b"PDF:" + source.read_bytes())
    monkeypatch.setattr(office, "get_db", lambda: bucket)
    monkeypatch.setattr(office, "active_task_identity", lambda db, user, org: db.active)
    monkeypatch.setattr(file_browse, "get_db", lambda: bucket)
    monkeypatch.setattr(file_browse, "active_task_identity", lambda db, user, org: db.active)
    app = _build_app(tmp_path)
    app.include_router(office.router, prefix="/files")

    def actor(user, org="org"):
        ctx = OrgContext(user_id=user, org_id=org)
        app.dependency_overrides[get_org_context] = lambda: ctx
        file = Path(office.get_executor(ctx).workspace_root) / NAME
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(user.encode())
        os.utime(file, (12345, 12345))
        return file

    return TestClient(app), actor, bucket


def test_identical_relative_path_and_mtime_never_reuse_another_owners_pdf(preview):
    client, actor, bucket = preview
    for user in ("one", "two"):
        actor(user)
        assert client.post(ROUTE, json={"workspace_path": NAME}).content == b"PDF:" + user.encode()
    assert len(bucket.data) == 2


def test_url_and_path_share_only_current_version(preview):
    client, actor, bucket = preview
    file = actor("one")
    url = "https://offline.invalid/workspace/org/org/one/" + quote(NAME) + "?sig=private"
    old = "workspace-preview-cache/4e3b4a9d381dac520d30dba89f530676_12345.pdf"
    bucket.data[old] = b"obsolete"
    first = client.post(ROUTE, json={"url": url})
    assert first.content == b"PDF:one"
    assert "no-store" in first.headers["cache-control"]
    assert client.post(ROUTE, json={"workspace_path": NAME}).content == first.content
    assert len(set(bucket.lookups)) == 1 and old not in bucket.lookups
    file.write_bytes(b"new")
    os.utime(file, (12345, 12345))
    assert client.post(ROUTE, json={"url": url}).content == b"PDF:new"
    assert len(set(bucket.lookups)) == 2
    assert all(key.startswith("workspace-preview-cache/v2/") for key in bucket.lookups)
    assert bucket.data[old] == b"obsolete"
    file.unlink()
    assert client.post(ROUTE, json={"url": url}).status_code == 404
    assert len(bucket.lookups) == 3


def test_personal_and_org_are_distinct_even_for_same_user(preview):
    client, actor, bucket = preview
    for org in (None, "one", "two"):
        actor("owner", org)
        assert client.post(ROUTE, json={"workspace_path": NAME}).content == b"PDF:owner"
    assert len(set(bucket.lookups)) == 3


def test_reject_invalid_or_foreign_before_lookup(preview):
    client, actor, bucket = preview
    foreign = actor("other")
    actor("one")
    url = "https://offline.invalid/workspace/org/org/other/" + quote(NAME) + "?sig=private"
    for body, code in [
        ({"url": url}, 403), ({"workspace_path": str(foreign)}, 403),
        ({"workspace_path": NAME, "url": url}, 400), ({}, 400),
        ({"url": "https://offline.invalid/nonworkspace/name.doc"}, 400),
    ]:
        result = client.post(ROUTE, json=body)
        assert result.status_code == code
        assert "private" not in result.text and str(foreign) not in result.text
    assert client.get("/files/workspace/preview", params={"url": url}).status_code == 403
    assert not bucket.lookups


def test_revocation_and_replacement_during_conversion(preview, monkeypatch):
    client, actor, bucket = preview
    file = actor("one")
    request = {"workspace_path": NAME}

    def convert(snapshot):
        file.write_bytes(b"replacement")
        assert snapshot.read_bytes() == b"one"
        return b"PDF"

    monkeypatch.setattr(office, "_convert_to_pdf_sync", convert)
    assert client.post(ROUTE, json=request).status_code == 409
    assert not bucket.data

    def revoke(_):
        bucket.active = False
        return b"PDF"

    monkeypatch.setattr(office, "_convert_to_pdf_sync", revoke)
    assert client.post(ROUTE, json=request).status_code == 403
    assert not bucket.data
    monkeypatch.setattr(office, "_convert_to_pdf_sync", lambda _: b"PDF")
    bucket.active = True
    assert client.post(ROUTE, json=request).content == b"PDF"
    bucket.active = False
    assert client.post(ROUTE, json=request).status_code == 403


def test_disabled_and_lost_access_never_read_cached_object(preview, monkeypatch):
    client, actor, bucket = preview
    other = actor("other")
    file = actor("one")
    body = {"workspace_path": NAME}
    assert client.post(ROUTE, json=body).status_code == 200
    bucket.active = False
    assert client.post(ROUTE, json=body).status_code == 403
    bucket.active = True
    file.unlink()
    file.symlink_to(other)
    assert client.post(ROUTE, json=body).status_code == 403
    monkeypatch.setattr(get_settings(), "file_workspace_enabled", False)
    assert client.post(ROUTE, json=body).status_code == 403
    assert len(bucket.lookups) == 1


@pytest.mark.parametrize("mode", ["inline", "attachment"])
@pytest.mark.parametrize("org", [None, "org"])
def test_disabled_actor_cannot_read_original(preview, mode, org):
    client, actor, bucket = preview
    actor("one", org)
    bucket.active = False
    response = client.get("/files/workspace/preview", params={"path": NAME, "disposition": mode})
    assert response.status_code == 403
    assert b"one" not in response.content


def test_get_reads_open_file_even_after_path_replacement(preview, monkeypatch):
    client, actor, _ = preview
    other = actor("other")
    file = actor("one")
    normal = file_browse.open_preview_file

    def swap(target, root):
        source = normal(target, root)
        file.unlink()
        file.symlink_to(other)
        return source

    monkeypatch.setattr(file_browse, "open_preview_file", swap)
    response = client.get("/files/workspace/preview", params={"path": NAME}, headers={"Range": "bytes=0-1"})
    assert response.status_code == 206
    assert response.content == b"on"
