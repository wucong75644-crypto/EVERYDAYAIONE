"""Single-original reader regressions with synthetic tables."""
import hashlib
import os

import pytest

from services.agent.original_file_analysis import (
    ORIGINAL_MAX_BYTES, read_original,
)
from services.file_resources import FileTargetError, file_version


def test_private_reads_do_not_use_shared_state(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("shared state or conversion was used")

    monkeypatch.setattr("services.agent.file_path_cache.get_file_cache", forbidden)
    for user in ("one", "two"):
        root = tmp_path.resolve() / user
        root.mkdir()
        path = root / "data.csv"
        raw = f'id,label\r\n001,"{user},\nvalue"\r\n'.encode()
        path.write_bytes(raw)
        version = file_version(path)
        assert read_original(root, path.name, version, expected_digest=hashlib.sha256(raw).hexdigest()) == raw
        with pytest.raises(FileTargetError):
            read_original(root, path.name, version, expected_digest="0" * 64)
        assert list(root.iterdir()) == [path]
        path.write_bytes(b"id,label\n1,changed")
        with pytest.raises(FileTargetError):
            read_original(root, path.name, version)


def test_reject_links_aliases_and_directories(tmp_path):
    root = tmp_path.resolve()
    (root / "dir").mkdir()
    path = root / "dir" / "a.csv"
    path.write_bytes(b"id\n1")
    (root / "link").symlink_to(path.parent)
    (root / "alias.csv").symlink_to(path)
    for candidate in ("dir", "link/a.csv", "alias.csv", str(path), "./dir/a.csv",
                      "../dir/a.csv", "dir//a.csv", "dir/../dir/a.csv"):
        with pytest.raises(FileTargetError):
            read_original(root, candidate, file_version(path))
    os.link(path, root / "hard.csv")
    with pytest.raises(FileTargetError):
        read_original(root, "dir/a.csv", file_version(path))


def test_directory_replaced_after_open(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    folder = root / "dir"
    folder.mkdir()
    path = folder / "a.csv"
    path.write_bytes(b"id\n1")
    version = file_version(path)
    fdopen = os.fdopen

    def swap(*args, **kwargs):
        folder.rename(root / "old")
        folder.mkdir()
        path.write_bytes(b"id\n2")
        return fdopen(*args, **kwargs)

    monkeypatch.setattr(os, "fdopen", swap)
    with pytest.raises(FileTargetError):
        read_original(root, "dir/a.csv", version)


@pytest.mark.parametrize("name", ["oversize.csv", "binary.csv", "staging/a.csv", ".hidden/a.csv", "a.xlsx"])
def test_private_read_rejects_out_of_scope_inputs(tmp_path, name):
    root = tmp_path.resolve()
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"binary\0" if name == "binary.csv" else b"id\n1")
    if name == "oversize.csv":
        os.truncate(path, ORIGINAL_MAX_BYTES + 1)
    with pytest.raises(FileTargetError) as exc:
        read_original(root, name, file_version(path))
    assert name not in str(exc.value)
