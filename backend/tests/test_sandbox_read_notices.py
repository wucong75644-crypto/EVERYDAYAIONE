"""Exercise the worker in-process, without a kernel or any external services."""
import contextvars
import os
from unittest.mock import Mock

import pytest

from services.sandbox.sandbox_worker import _build_sandbox_globals, _exec_code, _read_warnings


LIMIT = "本次至少一次读取达到 2,000 行限制，是否还有后续行未知。"
SIZE = "本次至少一个输入大于 500 MiB。"


@pytest.fixture
def cell(tmp_path):
    source = tmp_path / "input.csv"
    source.write_text("x\n" + "".join(f"{i}\n" for i in range(2001)))
    g = _build_sandbox_globals(str(tmp_path), "", "")
    g.update(path=str(source), read=g["pd"].read_csv)
    return g


@pytest.mark.parametrize("count", [1999, 2000, 2001])
@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_default_notice_reports_limit_not_truncation(tmp_path, cell, capsys, count, kind):
    import pandas as pd

    data = pd.DataFrame({"x": range(count)})
    if kind == "csv":
        data.to_csv(cell["path"], index=False)
        code = "df = read(path)"
    else:
        source = tmp_path / "input.xlsx"
        data.to_excel(source, index=False, engine="openpyxl")
        cell["path"] = str(source)
        code = "df = pd.read_excel(path, header=0, engine='openpyxl')"
    status, text, outputs = _exec_code(code + "\nprint(len(df), df.iloc[-1, 0])", cell, 10)
    n = min(count, 2000)
    assert text == (LIMIT + "\n" if count >= 2000 else "") + f"{n} {n-1}"
    assert status == "ok" and outputs == []
    assert capsys.readouterr().out == ""


def test_size_and_limit_are_ordered_once_per_cell(cell, monkeypatch, capsys):
    size = 500 * 1024**2
    monkeypatch.setattr(os.path, "getsize", lambda _: size)
    assert _exec_code("print(len(read(path, nrows=None)))", cell, 10)[1] == "2001"
    size += 1
    code = "print = lambda *args: None\na = read(path)\nb = read(path)"
    assert _exec_code(code, cell, 10)[1] == SIZE + "\n" + LIMIT + "\n代码执行成功（无输出）"
    assert _exec_code("print(len(read(path, nrows=2000)))", cell, 10)[1] == SIZE + "\n2000"
    assert _exec_code("print('unchanged')", cell, 10)[1] == "unchanged"
    assert capsys.readouterr().out == ""


def test_preserve_blank_at_limit_and_unchanged_long_output(cell):
    with open(cell["path"], "w") as source:
        source.write("a,b\n" + "1,2\n" * 1999 + ",\n3,4\n")
    for length in (7999, 8000, 8001):
        cell["body"] = "x" * (length - 4) + "tail"
        assert _exec_code("df = read(path)\nprint(body)", cell, 10)[1] == LIMIT + "\n" + cell["body"]
        assert len(cell["df"]) == 2000
        assert cell["df"].iloc[-1].isna().all()
        assert _exec_code("df = read(path, nrows=1999)\nprint(body)", cell, 10)[1] == cell["body"]
        assert len(cell["df"]) == 1999


def test_terminal_conversion_and_closed_context(cell, capsys):
    class Result:
        def __str__(self):
            return str(len(cell["read"](cell["path"])))

    cell.update(value=Result(), capture=contextvars.copy_context)
    assert _exec_code("saved = capture()\nvalue", cell, 10)[1] == LIMIT + "\n2000"
    _exec_code("late = capture()", cell, 10)
    late = cell["late"]
    late.run(cell["read"], cell["path"])
    assert late.get(_read_warnings).closed and not late.get(_read_warnings).limited
    assert _read_warnings.get() is None
    assert capsys.readouterr().out == ""


def test_failure_and_timeout_reset_notices(cell, capsys):
    with pytest.raises(ZeroDivisionError):
        _exec_code("df = read(path)\n1/0", cell, 10)
    for error in (TimeoutError, KeyboardInterrupt):
        cell["stop"] = Mock(side_effect=error)
        if error is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                _exec_code("df = read(path)\nstop()", cell, 10)
        else:
            status, text, _ = _exec_code("df = read(path)\nstop()", cell, 10)
            assert status == "timeout" and LIMIT not in text
        assert _read_warnings.get() is None
        assert _exec_code("print('next')", cell, 10)[1] == "next"
    assert capsys.readouterr().out == ""


def test_advertised_parquet_examples_use_constrained_connection(tmp_path, monkeypatch, capsys):
    import duckdb
    from services.tools.definitions.code_schemas import build_code_tools

    # The worker installs its own connection in the isolated interpreter.
    monkeypatch.setattr(duckdb, 'default_connection', duckdb.default_connection)
    staging = tmp_path / "staging"
    staging.mkdir()
    namespace = _build_sandbox_globals(str(tmp_path), str(staging), "")
    con = namespace["duckdb"].default_connection
    try:
        path = staging / "季度 ' 销售.parquet"
        con.sql("SELECT * FROM range(2031)").write_parquet(str(path))
        namespace["path"] = str(path)
        guide = build_code_tools()[0]["function"]["description"]
        example = guide[guide.index("  con = duckdb.default_connection"):].splitlines()[:3]
        code = "\n".join(line.strip() for line in example)
        status, output, _ = _exec_code(code, namespace, 10)
        assert status == "ok" and "(2031,)" in output
        assert namespace["con"] is con
        assert duckdb.__version__ in guide
        assert 'AS "行数"' in code and "read_parquet(?)" in code
    finally:
        con.close()
