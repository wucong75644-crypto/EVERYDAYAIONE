"""Compare the preset pandas readers with same-engine, same-limit reads."""
import pandas as pd
import pytest

from services.sandbox.sandbox_worker import _build_sandbox_globals, _exec_code


@pytest.fixture
def scope(tmp_path):
    return _build_sandbox_globals(str(tmp_path), "", "")


@pytest.mark.parametrize("kind", ["xlsx", "csv"])
@pytest.mark.parametrize("limit", [0, 2, None])
def test_preserve_native_frame(scope, tmp_path, kind, limit):
    source = tmp_path / f"rows.{kind}"
    frame = pd.DataFrame({"a": ["x", "NA", "y"], "Unnamed: real": [None] * 3})
    options = {"nrows": limit}
    if kind == "xlsx":
        frame.to_excel(source, index=False, engine="openpyxl")
        method = "read_excel"
        options["engine"] = "openpyxl"
    else:
        frame.to_csv(source, index=False)
        method = "read_csv"
        options["sep"] = ","
    actual = getattr(scope["pd"], method)(source, **options)
    pd.testing.assert_frame_equal(actual, getattr(pd, method)(source, **options))


def test_sheet_selection_and_header(scope, tmp_path):
    path = tmp_path / "target.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame({"item": [1, 2], "amount": [3, 4], "qty": [5, 6]}).to_excel(
            writer, sheet_name="Cover", startrow=1, index=False)
        pd.DataFrame({"a": [1, 4], "b": [2, 5], "c": [3, 6]}).to_excel(
            writer, sheet_name="Target", index=False)
    read = scope["pd"].read_excel
    for options in ({}, {"header": None}, {"header": 0}, {"skiprows": 1}):
        pd.testing.assert_frame_equal(
            read(path, sheet_name="Target", engine="openpyxl", **options),
            pd.read_excel(path, sheet_name="Target", engine="openpyxl", **options))
    with pytest.raises(ValueError):
        read(path, sheet_name="Tar-get", engine="openpyxl")


@pytest.mark.parametrize("selection", [None, [0, 1]])
def test_multi_sheet_limit(scope, tmp_path, selection):
    source = tmp_path / "many.xlsx"
    with pd.ExcelWriter(source, engine="openpyxl") as writer:
        for count in [1, 2001]:
            pd.DataFrame({"x": range(count)}).to_excel(writer, sheet_name=str(count), index=False)
    scope.update(source=source, selection=selection)
    code = "frames = pd.read_excel(source, sheet_name=selection, engine='openpyxl')"
    status, text, _ = _exec_code(code, scope, 10)
    assert status == "ok" and text.count("2,000") == 1
    expected = pd.read_excel(source, sheet_name=selection, engine="openpyxl", nrows=2000)
    assert list(scope["frames"]) == list(expected)
    for key in expected:
        pd.testing.assert_frame_equal(scope["frames"][key], expected[key])


@pytest.mark.parametrize("option", [{"chunksize": 0}, {"chunksize": True}, {"iterator": True}])
def test_no_unbounded_reader(scope, tmp_path, option):
    path = tmp_path / "rows.csv"
    path.write_text("x\n1\n2\n")
    with pytest.raises(ValueError, match="chunksize.*iterator"):
        scope["pd"].read_csv(path, **option)


@pytest.mark.parametrize("option", [{"chunksize": 2}, {"iterator": True}])
def test_reject_reader_before_touching_stream(scope, option):
    import io

    source = io.StringIO("x\n1\n2\n")
    with pytest.raises(ValueError, match="chunksize.*iterator"):
        scope["pd"].read_csv(source, **option)
    assert not source.closed
    assert source.tell() == 0
    assert scope["pd"].read_csv(source, iterator=False)["x"].tolist() == [1, 2]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gbk", "utf-16"])
def test_csv_chunks_span_quoted_records(scope, tmp_path, encoding):
    path = tmp_path / "rows.csv"
    path.write_text('货号;数量;备注\n' + ''.join(
        f'{i:05};{i};"含;分隔符\n和""引号"""\n' for i in range(50003)), encoding=encoding)
    opts = dict(encoding=encoding, dtype={"货号": str}, usecols=["货号", "数量"], sep=";")
    scope.update(path=path, opts=opts)
    status, text, _ = _exec_code(
        "df = pd.concat(pd.read_csv(path, chunksize=5000, **opts))", scope, 10)
    assert status == "ok" and "未确认" not in text and "2,000" not in text
    pd.testing.assert_frame_equal(scope["df"], pd.read_csv(path, **opts))


@pytest.mark.parametrize("bad", ["3,4,5", "3", '"3,4', "3,4\0"])
@pytest.mark.parametrize("options", [{"nrows": None}, {"chunksize": 50000}])
def test_csv_reject_bad_width_on_boundary(scope, tmp_path, bad, options):
    path = tmp_path / "rows.csv"
    path.write_text("x,y\n" + "1,2\n" * 100000 + bad + "\n")
    with pytest.raises(ValueError, match="CSV"):
        list(scope["pd"].read_csv(path, usecols=["x"], sep=",", **options))


@pytest.mark.parametrize("opt", [dict(on_bad_lines="skip"), dict(encoding_errors="ignore"),
                                  dict(skiprows=1), dict(sep="::"), dict(engine="python")])
def test_csv_chunks_unsupported_options(scope, tmp_path, opt):
    path = tmp_path / "rows.csv"
    path.write_text("x,y\n1,2\n")
    with pytest.raises(ValueError, match="分块"):
        scope["pd"].read_csv(path, chunksize=1, **opt)


def test_csv_chunks_limit_and_close(scope, tmp_path):
    path = tmp_path / "rows.csv"
    path.write_text("x\n1\n2\n3\n4\n5\n")
    scope.update(path=path)
    status, text, _ = _exec_code(
        "r = pd.read_csv(path, chunksize=2)\nprint(next(r).x.tolist())", scope, 10)
    assert status == "ok" and "未确认" in text and "[1, 2]" in text
    assert list(scope["r"]) == []
    status, text, _ = _exec_code(
        "print(sum(map(len, pd.read_csv(path, chunksize=2, nrows=3))))", scope, 10)
    assert status == "ok" and "未确认" in text and text.endswith("3")
    with scope["pd"].read_csv(path, chunksize=2, iterator=True) as chunks:
        with pytest.raises(ValueError):
            chunks.read()
        with pytest.raises(ValueError):
            chunks.get_chunk(3)
        assert chunks.read(1).x.tolist() == [1]
        assert chunks.get_chunk().x.tolist() == [2, 3]
        assert next(chunks).x.tolist() == [4, 5]


def test_excel_size_guard(scope, tmp_path, monkeypatch):
    from services.sandbox import input_checks
    monkeypatch.setattr(input_checks, "_MAX_EXCEL_FILE_SIZE_MB", 0)
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"bad")
    with pytest.raises(ValueError, match="MiB"):
        scope["pd"].read_excel(path)


@pytest.mark.parametrize("mode", ["nrows=None", "chunksize=2", "nrows=2"])
def test_ambiguous_csv_encoding_warns_and_preserves_gbk(scope, tmp_path, monkeypatch, mode):
    import chardet
    monkeypatch.setattr(chardet, "detect", lambda _: {"encoding": "ISO-8859-1", "confidence": 0.99})
    path = tmp_path / "orders.csv"
    path.write_bytes("编号,说明\n1,纸笔\n".encode("gbk"))
    scope["path"] = path
    expr = f"pd.read_csv(path, {mode})"
    if "chunksize" in mode:
        expr = f"pd.concat({expr})"
    status, text, _ = _exec_code(f"print({expr}.说明.iloc[0])", scope, 10)
    assert status == "ok" and "encoding" in text and text.endswith("纸笔")
    assert _exec_code("print(pd.read_csv(path, encoding='gbk').说明.iloc[0])", scope, 10)[1] == "纸笔"


def test_checked_csv_small_buffer_preserves_record_and_limit():
    import io
    from services.sandbox.csv_chunks import _CheckedText

    source = io.StringIO('x,y\n\n  \n1,"a\n\nb"\n2,c\n3,bad,width\n')
    reader = _CheckedText(source, ",", True, 2)
    assert reader.read(0) == ""
    assert reader.read(1) == "x,y\n"
    assert reader.read(1) == '1,"a\n\nb"\n'
    assert reader.read(20) == "2,c\n"
    assert reader.read(1) == ""
    assert reader.rows == 2 and not reader.eof
    assert source.read() == "3,bad,width\n"


def test_offered_excel_example_reads_past_preview(scope, tmp_path, monkeypatch):
    from services.tools import build_legacy_catalog
    from tests.test_catalog_usage_24 import lookup

    monkeypatch.chdir(tmp_path)
    folder = tmp_path / '报表'
    folder.mkdir()
    frame = pd.DataFrame({'编号': range(2001)})
    with pd.ExcelWriter(folder / '销售明细.xlsx', engine='openpyxl') as writer:
        frame.to_excel(writer, sheet_name='数据', index=False, startrow=1)
        writer.sheets['数据']['A1'] = '标题'
        frame.iloc[:2].to_excel(writer, sheet_name='摘要', index=False, startrow=1)
    page = lookup(build_legacy_catalog(), 'code_execute')
    assert page['example_status'] == 'verified'
    assert 'duckdb_excel_available' in page['description']
    assert '24h 自动清' not in page['description']
    sample = page['excel']['examples']
    assert sample['invalid']['field'] == 'description'
    status, text, _ = _exec_code(sample['valid']['code'], scope, 10)
    assert status == 'ok' and '(2001, 1)' in text
    pd.testing.assert_frame_equal(scope['df'], frame)
    preview = scope['pd'].read_excel(scope['path'], sheet_name=None, header=1)
    assert {key: len(value) for key, value in preview.items()} == {'数据': 2000, '摘要': 2}
