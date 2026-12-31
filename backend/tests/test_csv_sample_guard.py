"""Check inferred delimiters with synthetic local input only."""
import pytest

from services.sandbox.sandbox_worker import _build_sandbox_globals


@pytest.fixture
def read(tmp_path):
    path = tmp_path / "sample.csv"
    proxy = _build_sandbox_globals(str(tmp_path), "", "")["pd"]

    def load(source, codec="utf-8", **kwargs):
        path.write_bytes(source.encode(codec))
        return proxy.read_csv(str(path), **kwargs)

    return load


@pytest.mark.parametrize("codec,header", [("utf-8", "x"), ("gbk", "春")])
def test_preserve_one_column(read, codec, header, monkeypatch):
    monkeypatch.setattr("services.agent.data_query_cache.detect_encoding", lambda _: "ascii")
    df = read(header + "\n" + "1\n" * 2001, codec, nrows=None)
    assert list(df) == [header]
    assert df.iloc[:, 0].tolist() == [1] * 2001


@pytest.mark.parametrize("source", [
    "key\n" + "a|b\n" * 50,
    '"x|y"\n' + "a|b\n" * 50,
    "key\n" + "a,b\n" * 50,
    "x" * 8192 + "|y\n" + "a|b\n" * 40,
], ids=["key", "quoted", "comma", "long"])
def test_ambiguous_sample_requires_explicit_separator(read, source):
    with pytest.raises(ValueError, match="sep.*delimiter") as error:
        read(source)
    assert "sample.csv" not in str(error.value)


@pytest.mark.parametrize("sep", [",", "|", "1", "A", ":", "\t", " ", "\x1f"])
def test_supported_separators(read, sep):
    df = read(f"x{sep}y\n" + f"2{sep}3\n" * 31)
    assert list(df) == ["x", "y"]
    assert df.iloc[-1].tolist() == [2, 3]


def test_quoted_and_explicit(read):
    assert read('"age"\n' + '"1"\n' * 25).shape == (25, 1)
    assert read('"a\nb"|c\n' + '"z\nx"|1\n' * 30).iloc[0, 0] == "z\nx"
    source = "key\n" + "a|b\n" * 50
    assert read(source, sep=",").iloc[0, 0] == "a|b"
    assert read(source, delimiter="|").iloc[0, 0] == "b"


@pytest.mark.parametrize("other", [";", "|", "\t"])
def test_two_stable_interpretations(read, other):
    source = f"a,b{other}c\n" + f"1,2{other}3\n" * 10
    with pytest.raises(ValueError, match="sep.*delimiter"):
        read(source)
    assert read(source, sep=",").iloc[0, 1] == f"2{other}3"
    assert read(source, sep=other).iloc[0, 0] == "1,2"
    quoted = f'a,"b{other}c"\n' + f'1,"2{other}3"\n' * 10
    assert read(quoted).iloc[0, 1] == f"2{other}3"


def test_default_comma_index_and_missing_trailing_value(read):
    with pytest.raises(ValueError, match="sep.*delimiter"):
        read("x,y\n1,2,3\n")
    assert read("x,y,z\n" + "1,2\n" * 50).iloc[0, :2].tolist() == [1, 2]


def test_explicit_gbk(read):
    df = read("春\n" + "1\n" * 2001, "gbk", encoding="gbk")
    assert list(df) == ["春"]
    assert df.iloc[:, 0].tolist() == [1] * 2000


def test_only_unprotected_boundaries_count(read):
    source = 'name,"region;count"\n' + 'AAA;BBB,"North;9"\n' * 10
    assert read(source).iloc[0].tolist() == ["AAA;BBB", "North;9"]
    frame = read(",,,name\n" + ",,,1\n" * 3000)
    assert frame.shape == (2000, 4)
    assert frame.iloc[:, :3].isna().all(axis=None)
    assert frame["name"].eq(1).all()
    with pytest.raises(ValueError, match="sep.*delimiter"):
        read("ab" + "x" * 8192 + "|y\na|b\n")


@pytest.mark.parametrize("header,value,sep", [("name", "a|b", "a"), ("abc", "a,b", "b")])
def test_empty_column_and_data_only_conflict(read, header, value, sep):
    source = header + "\n" + (value + "\n") * 50
    with pytest.raises(ValueError, match="sep.*delimiter"):
        read(source)
    assert read(source, sep=sep).shape == (50, 2)


def test_ordinary_empty_column(read):
    assert read("x,y\n" + "1,\n" * 50).shape == (50, 2)
    assert read("x,y\n" + '"a|b",\n' * 50).iloc[0, 0] == "a|b"
