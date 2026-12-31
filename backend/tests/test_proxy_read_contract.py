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


@pytest.mark.parametrize("option", [{"chunksize": 1}, {"iterator": True}])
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
