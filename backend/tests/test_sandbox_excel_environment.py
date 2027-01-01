"""Verify the advertised Excel reader on the preset connection, not a separate engine."""
import platform
import sys

import duckdb
import pandas as pd
import pytest

from services.sandbox import duckdb_excel
from services.sandbox.sandbox_worker import _build_sandbox_globals


@pytest.fixture
def build(tmp_path, monkeypatch):
    monkeypatch.setattr(duckdb, "default_connection", duckdb.default_connection)
    scopes = []

    def start():
        scope = _build_sandbox_globals(str(tmp_path), str(tmp_path / "stage"), "")
        scopes.append(scope["duckdb"].default_connection)
        return scope

    yield start
    for conn in scopes:
        conn.close()


def test_manifest_pdf_reader():
    import pdfplumber
    assert callable(pdfplumber.open)


@pytest.mark.skipif((sys.platform, platform.machine()) not in {
    ("linux", "x86_64"), ("darwin", "arm64")
}, reason="No platform wheel declared in requirements")
def test_offline_excel_survives_kernel_restart(build, tmp_path):
    source = tmp_path / "gap.xlsx"
    pd.DataFrame({"qty": [2, None, 7]}).to_excel(source, index=False)
    for _ in range(2):
        scope = build()
        assert scope["duckdb_excel_available"] is True
        conn = scope["duckdb"].default_connection
        assert conn.execute("SELECT current_setting('allow_unsigned_extensions'),"
                            "current_setting('autoinstall_known_extensions')").fetchone() == (False, False)
        assert conn.execute("SELECT count(qty),sum(qty) FROM read_xlsx(?,header=true,stop_at_empty=false)",
                            [str(source)]).fetchone() == (2, 9)
        conn.close()


@pytest.mark.parametrize("invalid", [False, True])
def test_unavailable_extension_retains_other_readers(build, tmp_path, monkeypatch, invalid):
    artifact = tmp_path / "excel.duckdb_extension"
    if invalid:
        artifact.write_bytes(b"not a valid extension")
    monkeypatch.setattr(duckdb_excel, "_extension_path", lambda: artifact)
    scope = build()
    assert scope["duckdb_excel_available"] is False
    source = tmp_path / "sample.xlsx"
    pd.DataFrame({"qty": [3]}).to_excel(source, index=False)
    assert scope["pd"].read_excel(source)["qty"].tolist() == [3]
    csv = tmp_path / "sample.csv"
    csv.write_text("qty\n4\n")
    conn = scope["duckdb"].default_connection
    assert conn.execute("SELECT sum(qty) FROM read_csv_auto(?)", [str(csv)]).fetchone() == (4,)
    assert conn.execute("SELECT current_setting('autoinstall_known_extensions')").fetchone() == (False,)


def test_worker_mounts_skills_read_only(monkeypatch):
    from services.sandbox import kernel_manager as km
    monkeypatch.setattr(km, "_NSJAIL_PATH", "/usr/sbin/nsjail")
    manager = km.KernelManager(nsjail_cfg="/example.cfg")
    cmd = manager._build_command("/ws", "/st", "/out", "/runtime/skills")
    assert cmd[cmd.index("/runtime/skills:/skills") - 1] == "-R"


@pytest.mark.parametrize("old, expected", [((256, 512), 32), ((16, 64), 16)])
def test_process_limit_before_serving_never_relaxes_existing_limit(monkeypatch, old, expected):
    import resource
    from services.sandbox.sandbox_worker import _apply_resource_limits
    applied = []
    monkeypatch.setattr(resource, "getrlimit", lambda _: applied[-1] if applied else old)
    monkeypatch.setattr(resource, "setrlimit", lambda _, limit: applied.append(limit))
    _apply_resource_limits()
    assert applied == [(expected, expected)]
