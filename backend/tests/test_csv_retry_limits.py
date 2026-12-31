"""CSV retries must retain the caller's limit policy across decoding attempts."""
import pytest

from services.sandbox.sandbox_worker import _build_sandbox_globals, _exec_code


@pytest.mark.parametrize("limit, expected", [
    ("", 2000), (", nrows=None", 2001), (", nrows=2000", 2000),
    (", nrows=5", 5), (", nrows=0", 0),
])
def test_gbk_retry_preserves_limit(tmp_path, monkeypatch, limit, expected):
    import pandas as pd

    path = tmp_path / "data.csv"
    # ASCII detection sample followed by GBK within the parser's first block.
    path.write_bytes(("id,v\n1," + "x" * 66000 + "春\n" +
                      "".join(f"{i},ok\n" for i in range(2, 2002))).encode("gbk"))
    attempts = []
    source_encodings = []
    def observe_source(*args, **kwargs):
        source_encodings.append(kwargs["encoding"])
        return open(*args, **kwargs)

    from services.sandbox import csv_chunks
    monkeypatch.setattr(csv_chunks, "open", observe_source, raising=False)
    original = pd.read_csv

    def observe(*args, **kwargs):
        attempts.append(kwargs.copy())
        return original(*args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", observe)
    scope = _build_sandbox_globals(str(tmp_path), "", "")
    scope["path"] = str(path)
    code = f"df = pd.read_csv(path, sep=','{limit})\nprint(len(df))"
    status, text, _ = _exec_code(code, scope, 10)
    params = {"sep": ","}
    if "None" not in limit:
        params["nrows"] = expected
    if "None" in limit:
        # The checked stream owns decoding, pandas gets decoded text.
        assert source_encodings == ["utf-8-sig", "gbk"]
        assert attempts == [params, params]
    else:
        assert attempts == [params, dict(params, encoding="gbk")]
    assert status == "ok"
    prefix = "" if limit else "本次至少一次读取达到 2,000 行限制，是否还有后续行未知。\n"
    assert text == prefix + str(expected)
    if expected:
        assert scope["df"].iloc[0]["v"].endswith("春")
        assert scope["df"].iloc[-1]["id"] == expected
