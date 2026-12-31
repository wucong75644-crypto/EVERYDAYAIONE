"""Single-original reader and local preview regressions with synthetic tables."""
import hashlib
import json
import os

import pytest

from services.agent.file_analysis_service import (
    ORIGINAL_MAX_BYTES, analyze_original, read_original,
)
from services.file_resources import FileTargetError, file_version


def test_private_previews_do_not_use_shared_state(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("shared state or conversion was used")

    monkeypatch.setattr("services.agent.file_path_cache.get_file_cache", forbidden)
    monkeypatch.setattr("services.agent.data_query_cache.ensure_parquet_cache_csv", forbidden)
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
        result = analyze_original(raw, ".CSV")
        assert result.metadata == {"isolated_file_analysis": True}
        view = json.loads(result.summary.split("\n", 1)[1])
        assert view["first_samples_after_first"] == [["001", f"{user},\nvalue"]]
        assert view["records_after_first"] == 1
        assert list(root.iterdir()) == [path]
        path.write_bytes(b"id,label\n1,changed")
        with pytest.raises(FileTargetError):
            read_original(root, path.name, version)


def test_coverage_without_sample_overflow():
    row = "\t".join(["宽" * 81] * 16 + ["HIDDEN"])
    raw = ("\n".join([row] * 4 + [row.replace("宽", "LAST")])).encode("gbk")
    result = analyze_original(raw, ".tsv")
    view = json.loads(result.summary.split("\n", 1)[1])
    assert view["records_after_first"] == 4 and view["column_count"] == 17
    assert view["first_record"][0] == "宽" * 80
    assert view["values_truncated"] and view["columns_truncated"] and view["rows_truncated"]
    assert "HIDDEN" not in result.summary and "LAST" not in result.summary


@pytest.mark.parametrize("raw,ext", [
    (b"", ".csv"), (b"private\0", ".csv"), (b"private", ".xlsx"),
    (b"id\nprivate,2", ".csv"), (b'id\n"private', ".csv"),
    (b"x" * (ORIGINAL_MAX_BYTES + 1), ".csv"),
])
def test_failed_preview_does_not_reveal_values(raw, ext):
    result = analyze_original(raw, ext)
    assert result.status == "error" and "private" not in repr(result)
    assert analyze_original(b"id\n1", ".csv").status == "success"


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
