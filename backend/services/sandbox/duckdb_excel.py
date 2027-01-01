"""Load only the signed Excel payload packaged in the read-only Python environment."""
from pathlib import Path
import sysconfig

import duckdb


def _extension_path() -> Path:
    return (Path(sysconfig.get_path("purelib")) / "duckdb_extension_excel" /
            "extensions" / f"v{duckdb.__version__}" / "excel.duckdb_extension")


def enable_excel(connection: duckdb.DuckDBPyConnection) -> bool:
    """Probe the actual connection. Never install packages or use a workspace copy."""
    try:
        connection.execute("SET autoinstall_known_extensions = false")
        if connection.execute("SELECT current_setting('allow_unsigned_extensions')").fetchone() != (False,):
            return False
        path = _extension_path()
        if not path.is_file():
            return False
        # LOAD takes a literal. DuckDB verifies the binary signature, ABI and version.
        escaped = str(path).replace("'", "''")
        connection.execute(f"LOAD '{escaped}'")
        return connection.execute(
            "SELECT EXISTS (SELECT 1 FROM duckdb_extensions() WHERE extension_name='excel' AND loaded)"
            " AND EXISTS (SELECT 1 FROM duckdb_functions() WHERE function_name='read_xlsx'"
            " AND function_type='table')"
        ).fetchone() == (True,)
    except (OSError, duckdb.Error):
        # Optional extension failure leaves CSV, Parquet and Python readers usable.
        return False
