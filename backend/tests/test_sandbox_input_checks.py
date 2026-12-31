"""Read original data through the sandbox and validate containers before opening."""

import zipfile

import openpyxl
import pytest

from services.sandbox.input_checks import validate_xlsx_safety
from services.sandbox.sandbox_worker import _build_sandbox_globals


def test_normal_xlsx_passes(tmp_path):
    path = tmp_path / "normal.xlsx"
    book = openpyxl.Workbook()
    book.active.append(["a", "b"])
    book.active.append([1, 2])
    book.save(path)
    book.close()
    validate_xlsx_safety(str(path))


@pytest.mark.parametrize("content,reason", [
    (None, "无法读取"),
    (b"%PDF-1.4 fake pdf content " * 100, "格式"),
    (b"PK\x03\x04truncated", "损坏"),
])
def test_invalid_workbook_is_rejected_without_host_path(tmp_path, content, reason):
    path = tmp_path / "report.xlsx"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ValueError, match=reason) as exc:
        validate_xlsx_safety(str(path))
    assert str(tmp_path) not in str(exc.value)


def test_zip_bomb_rejected(tmp_path):
    path = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("payload.bin", bytes(10 * 1024 * 1024))
    with pytest.raises(ValueError, match="压缩比"):
        validate_xlsx_safety(str(path))


def test_entry_limit(tmp_path):
    path = tmp_path / "many.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        for i in range(1000):
            archive.writestr(str(i), b"x")
    validate_xlsx_safety(str(path))
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("extra", b"x")
    with pytest.raises(ValueError, match="条目"):
        validate_xlsx_safety(str(path))


@pytest.mark.parametrize("codec,names", [
    ("utf-8", ["张三", "李四", "王五"]),
    ("gbk", ["张三", "李四", "王五"]),
    ("gb2312", ["张三", "李四"]),
    ("utf-8-sig", ["张三", "李四"]),
    ("gb18030", ["张三", "李𠀀"]),
    ("latin-1", ["Müller", "François", "Søren"]),
    ("gbk", ["张三"]),
])
def test_original_csv_preserves_every_name(tmp_path, codec, names):
    expected = names * (20 if len(names) > 1 else 1)
    path = tmp_path / "report.csv"
    content = "id,name\n" + "".join(f"{i},{name}\n" for i, name in enumerate(expected))
    path.write_bytes(content.encode(codec))
    proxy = _build_sandbox_globals(str(tmp_path), "", "")["pd"]
    options = {"encoding": codec} if codec in {"gb18030", "latin-1"} else {}
    frame = proxy.read_csv(str(path), sep=",", **options)
    assert frame["name"].tolist() == expected
    assert frame["id"].tolist() == list(range(len(expected)))
